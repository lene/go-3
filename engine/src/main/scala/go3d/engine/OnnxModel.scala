package go3d.engine

import ai.onnxruntime.{OnnxTensor, OrtEnvironment, OrtSession}
import com.typesafe.scalalogging.LazyLogging
import go3d.Game
import go3d.client.MoveEngineError

import java.nio.FloatBuffer
import java.nio.file.{Files, Path}
import java.util.Arrays
import scala.collection.immutable.ArraySeq
import scala.jdk.CollectionConverters.*
import scala.jdk.OptionConverters.*
import scala.util.{Failure, Success, Try, Using}

/** Where ONNX Runtime evaluates a model: on the CPU, or on the GPU with the CUDA provider. */
enum Device:
  case Cpu, Cuda

  /** The name of the device on the command line and in reports: `cpu` or `cuda`. */
  def name: String = toString.toLowerCase

object Device:
  /** The device named `name`, as on the command line: `cpu` or `cuda`. */
  def named(name: String): Option[Device] = values.find(_.name.equalsIgnoreCase(name))

/** A model generation loaded with ONNX Runtime, whose contract fits games of `size`, evaluated
  * on `device`.
  */
final class OnnxModel private (
    val path: Path,
    val size: Int,
    val komi: Double,
    val device: Device,
    environment: OrtEnvironment,
    session: OrtSession
) extends Evaluator
    with AutoCloseable:

  private val actions = Encoding.actionCount(size)

  def evaluate(game: Game): Try[Evaluation] = evaluateAll(Seq(game)).map(_.head)

  /** The evaluations of `games` in one session run, of a `[n, 5, s, s, s]` tensor for n games
    * (`docs/model-contract.md`), on the GPU filled up to a batch of [[OnnxModel.gpuBatch]]. A
    * failure names the model.
    */
  override def evaluateAll(games: Seq[Game]): Try[Seq[Evaluation]] =
    device match
      case Device.Cpu => evaluateIn(games, games.length)
      case Device.Cuda => evaluateIn(games, OnnxModel.gpuBatch(games.length))

  /** The evaluations of `games` in a batch of `slots`, at least as many as there are games: the
    * slots left over hold zeros, and what the network makes of them is dropped.
    */
  private[engine] def evaluateIn(games: Seq[Game], slots: Int): Try[Seq[Evaluation]] =
    if games.isEmpty then Success(Seq())
    else
      Using.Manager { use =>
        val count = games.length
        val planes = Array.concat(games.map(Encoding.encode)*)
        val board = FloatBuffer.wrap(Arrays.copyOf(planes, planes.length / count * slots))
        val shape = Array[Long](slots, Encoding.InputPlanes, size, size, size)
        val input = use(OnnxTensor.createTensor(environment, board, shape))
        val result = use(session.run(java.util.Map.of(OnnxModel.InputName, input)))
        for
          policy <- output(result, OnnxModel.PolicyOutput, slots * actions)
          value <- output(result, OnnxModel.ValueOutput, slots)
        yield (0 until count).map { n =>
          val logits = policy.slice(n * actions, (n + 1) * actions)
          Evaluation(ArraySeq.unsafeWrapArray(logits), value(n).toDouble)
        }
      }.flatten.recoverWith(error =>
        Failure(MoveEngineError(s"model $path: ${error.getMessage}", error))
      )

  def close(): Unit = session.close()

  /** The output `name` of `result`, if it is a tensor of `length` floats. */
  private def output(result: OrtSession.Result, name: String, length: Int): Try[Array[Float]] =
    result.get(name).toScala match
      case Some(tensor: OnnxTensor) =>
        val buffer = tensor.getFloatBuffer
        if buffer.remaining == length then Success(Array.tabulate(length)(buffer.get))
        else Failure(MoveEngineError(s"output $name has ${buffer.remaining} values, not $length"))
      case _ => Failure(MoveEngineError(s"no tensor output $name"))

object OnnxModel extends LazyLogging:
  val InputName: String = "board"
  val PolicyOutput: String = "policy"
  val ValueOutput: String = "value"
  val FileName: String = "model.onnx"

  val CandidatesDirName: String = "candidates"

  /** The batch in which `games` positions, at least one, go to the GPU: the next power of two, or
    * three quarters of it if that is enough. A CUDA convolution is several times slower when the
    * batch sizes keep changing among many than among a few (`docs/development.md`).
    */
  private[engine] def gpuBatch(games: Int): Int =
    val power = if games <= 1 then 1 else Integer.highestOneBit(games - 1) * 2
    val threeQuarters = power / 4 * 3
    if threeQuarters >= games then threeQuarters else power

  /** The directory of the promoted generation `generation` of size `size` in the model store
    * `store` (`docs/model-contract.md`, Storage).
    */
  def generationDir(store: Path, size: Int, generation: Int): Path =
    store.resolve(size.toString).resolve(generation.toString)

  /** The directory of the candidate for generation `generation`, until it is promoted or set
    * aside: `training/go3d_training/store.py` writes it there.
    */
  def candidateDir(store: Path, size: Int, generation: Int): Path =
    store.resolve(size.toString).resolve(CandidatesDirName).resolve(generation.toString)

  /** Where the promoted generation `generation` of size `size` is in the model store `store`. */
  def path(store: Path, size: Int, generation: Int): Path =
    generationDir(store, size, generation).resolve(FileName)

  /** Where the candidate for generation `generation` of size `size` is in the model store. */
  def candidatePath(store: Path, size: Int, generation: Int): Path =
    candidateDir(store, size, generation).resolve(FileName)

  /** The model at `path` for a game of `size` on the CPU, if its contract is what the engine and
    * the game expect.
    */
  def load(path: Path, size: Int): Try[OnnxModel] = load(path, size, Device.Cpu)

  /** The model at `path` for a game of `size`, if its contract is what the engine and the game
    * expect. On [[Device.Cuda]] it falls back to the CPU with a warning when the CUDA provider
    * cannot load, e.g. without a GPU, CUDA or cuDNN; the model's `device` tells which one it got.
    */
  def load(path: Path, size: Int, device: Device): Try[OnnxModel] =
    if !Files.isRegularFile(path) then Failure(MoveEngineError(s"no model at $path"))
    else
      val environment = OrtEnvironment.getEnvironment()
      session(environment, path, size, device)
        .recoverWith(error => Failure(MoveEngineError(s"model $path: ${error.getMessage}", error)))
        .flatMap { (session, used) =>
          Try(session.getMetadata.getCustomMetadata.asScala.toMap)
            .flatMap(ModelContract.check(_, size))
            .map(komi => new OnnxModel(path, size, komi, used, environment, session))
            .recoverWith { error =>
              session.close()
              Failure(MoveEngineError(s"model $path for size $size: ${error.getMessage}", error))
            }
        }

  /** `session` if it runs on an empty board of `size`, else its failure, with the session closed.
    * The CUDA provider loads cuDNN only when it runs a convolution, so a session on a machine
    * without it fails here, not in the first game.
    */
  private[engine] def probed(
      environment: OrtEnvironment,
      session: OrtSession,
      size: Int
  ): Try[OrtSession] =
    Using
      .Manager { use =>
        val shape = Array[Long](1, Encoding.InputPlanes, size, size, size)
        val board = FloatBuffer.wrap(Array.fill(shape.product.toInt)(0f))
        val input = use(OnnxTensor.createTensor(environment, board, shape))
        use(session.run(java.util.Map.of(InputName, input)))
        session
      }
      .recoverWith { error =>
        session.close()
        Failure(error)
      }

  /** A session of the model at `path` on `device`, or on the CPU if the CUDA provider fails. */
  private def session(
      environment: OrtEnvironment,
      path: Path,
      size: Int,
      device: Device
  ): Try[(OrtSession, Device)] =
    def cpu = Try(environment.createSession(path.toString)).map(_ -> Device.Cpu)
    device match
      case Device.Cpu => cpu
      case Device.Cuda =>
        Using(OrtSession.SessionOptions()) { options =>
          options.addCUDA()
          environment.createSession(path.toString, options)
        }.flatMap(probed(environment, _, size).map(_ -> Device.Cuda)).recoverWith { error =>
          val reason = error.getMessage
          logger.warn(s"the CUDA provider does not load, the model runs on the CPU: $reason")
          cpu
        }
