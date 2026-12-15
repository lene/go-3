package go3d.engine

import com.typesafe.scalalogging.LazyLogging
import go3d.Game
import go3d.client.{MoveEngine, MoveEngineError, MoveEngineProvider, MoveEngineSettings}
import software.amazon.awssdk.services.s3.S3Client

import java.nio.file.{Files, Paths}
import scala.util.{Failure, Success, Try, Using}

/** The strategy `model:<generation>`: a [[Search]] with generation `generation` of the game's
  * size from the model store, a local directory or `s3://<bucket>` ([[ModelBucket]]), whose
  * model is downloaded with a client from `client`. With a seed, the opening is sampled as in a
  * match ([[SearchPlayer]]), so that the server games of a test match differ. Registered in
  * `META-INF/services` for `BotClient` to find, which creates it with the AWS SDK's default
  * chain.
  */
final class ModelEngineProvider(client: () => S3Client) extends MoveEngineProvider
    with LazyLogging:
  def this() = this(() => ModelBucket.defaultClient())

  def prefix: String = ModelEngineProvider.Prefix

  def create(argument: String, settings: MoveEngineSettings, game: Game): Try[MoveEngine] =
    for
      generation <- argument.toIntOption.filter(_ >= 0).fold[Try[Int]](
        Failure(MoveEngineError(s"$prefix:$argument: a generation is a number from 0"))
      )(Success(_))
      (model, location) <- load(settings.modelStore, game.size, generation)
    yield
      if model.komi != game.komi then
        val komi = s"was made at komi ${model.komi}, the game has komi ${game.komi}"
        logger.warn(s"model $location $komi")
      settings.seed.fold[MoveEngine](Search(model, settings.simulations))(seed =>
        SeededEngine(SearchPlayer(model, settings.simulations), seed)
      )

  /** Generation `generation` of `size` from the model store `store`, and where it came from. */
  private def load(store: String, size: Int, generation: Int): Try[(OnnxModel, String)] =
    ModelBucket.bucketOf(store) match
      case None =>
        Try(OnnxModel.path(Paths.get(store), size, generation)).flatMap(path =>
          OnnxModel.load(path, size).map(_ -> path.toString)
        )
      case Some(bucket) if ModelBucket.isBucketName(bucket) => fromBucket(bucket, size, generation)
      case Some(_) =>
        val form = s"${ModelBucket.Scheme}<bucket>"
        Failure(MoveEngineError(s"model store $store is not $form with the name of an S3 bucket"))

  /** Generation `generation` of `size` from `bucket`, downloaded to a temporary file that is
    * deleted once ONNX Runtime has loaded it.
    */
  private def fromBucket(bucket: String, size: Int, generation: Int): Try[(OnnxModel, String)] =
    val location = ModelBucket.uri(bucket, ModelBucket.modelKey(size, generation))
    Try(Files.createTempDirectory(ModelEngineProvider.DownloadPrefix)).flatMap { directory =>
      val file = directory.resolve(OnnxModel.FileName)
      val model = Try(client())
        .recoverWith(error =>
          Failure(MoveEngineError(s"model $location: no S3 client: ${error.getMessage}", error))
        )
        .flatMap(Using(_)(ModelBucket(_).download(bucket, size, generation, file)).flatten)
        .flatMap(OnnxModel.load(_, size).recoverWith(error =>
          Failure(MoveEngineError(s"$location: ${error.getMessage}", error))
        ))
      Try(Files.deleteIfExists(file)).flatMap(_ => Try(Files.delete(directory))).failed.foreach(
        error => logger.warn(s"the download of $location stays in $directory: ${error.getMessage}")
      )
      model.map(_ -> location)
    }

object ModelEngineProvider:
  val Prefix: String = "model"

  /** The prefix of the temporary directory that a model from a bucket is downloaded to. */
  val DownloadPrefix: String = "go3d-model"
