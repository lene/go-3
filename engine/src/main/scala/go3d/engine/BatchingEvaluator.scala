package go3d.engine

import go3d.Game
import go3d.client.MoveEngineError

import java.util.ArrayList
import java.util.concurrent.{LinkedBlockingQueue, TimeUnit}
import java.util.concurrent.atomic.{AtomicBoolean, LongAdder}
import scala.annotation.tailrec
import scala.concurrent.duration.{DurationInt, FiniteDuration}
import scala.concurrent.{Await, Promise}
import scala.jdk.CollectionConverters.*
import scala.util.control.Exception.allCatch
import scala.util.control.NonFatal
import scala.util.{Failure, Success, Try}

/** `evaluator` shared by the games played at the same time: a thread of its own sends the
  * positions that their searches wait for to `evaluator.evaluateAll` together, at most
  * `maxBatch` at a time. Each search still waits for its one position, so every game plays the
  * moves it would play alone, at any batch size, when `evaluator` gives the same evaluations in a
  * batch. A batch is what waits when the last one is done, and what comes within
  * [[BatchingEvaluator.LingerNanos]] after its first position, up to `maxBatch`. With a
  * `maxBatch` of 1 a position is evaluated in the thread that asks for it.
  *
  * A batch that fails fails every evaluation in it, with the error of `evaluator`. Once closed,
  * waiting and later evaluations fail. A game waits at most `timeout` for its evaluation, and
  * `close` at most `timeout` for the batch being evaluated, so no game and no run waits forever.
  */
final class BatchingEvaluator(evaluator: Evaluator, maxBatch: Int, timeout: FiniteDuration)
    extends Evaluator
    with AutoCloseable:
  import BatchingEvaluator.{Request, Stop, Waiting}

  def this(evaluator: Evaluator, maxBatch: Int) =
    this(evaluator, maxBatch, BatchingEvaluator.EvaluationTimeout)

  private val queue = LinkedBlockingQueue[Request]()
  private val open = AtomicBoolean(true)
  private val batches = LongAdder()
  private val positions = LongAdder()
  private val worker =
    Thread.ofPlatform().daemon().name(BatchingEvaluator.ThreadName).start(() => serve())

  def evaluate(game: Game): Try[Evaluation] =
    if !open.get then Failure(BatchingEvaluator.closed)
    // one game at a time: a batch of one, without the hand-over to the thread
    else if maxBatch == 1 then evaluated(Vector(game)).map(_.head)
    else
      val waiting = Waiting(game, Promise[Evaluation]())
      queue.put(waiting)
      // close may have drained the queue before the put: then nothing would answer it
      if !open.get then
        val _ = waiting.result.tryFailure(BatchingEvaluator.closed)
      // a network that never answers fails the game after `timeout`, instead of hanging the run
      val _ = Try(Await.ready(waiting.result.future, timeout))
      val _ = waiting.result.tryFailure(timedOut)
      waiting.result.future.value.getOrElse(Failure(timedOut))

  private def timedOut: MoveEngineError = MoveEngineError(s"no evaluation within $timeout")

  /** The network calls so far. */
  def calls: Long = batches.sum

  /** The positions per network call so far, on average: 0 before the first. */
  def meanBatch: Double =
    val count = calls
    if count == 0 then 0.0 else positions.sum.toDouble / count

  /** Stops the thread after the batch it is evaluating, and fails the evaluations still waiting. A
    * thread whose batch does not end within `timeout` is left behind: it is a daemon thread.
    */
  def close(): Unit =
    if open.getAndSet(false) then
      queue.put(Stop)
      worker.join(timeout.toMillis)
    failWaiting()

  /** Evaluates batches until it meets [[Stop]], then fails what still waits. */
  private def serve(): Unit =
    try evaluateUntilStopped()
    finally
      open.set(false)
      failWaiting()

  @tailrec
  private def evaluateUntilStopped(): Unit =
    val requests = ArrayList[Request]()
    val _ = requests.add(queue.take())
    gather(requests, System.nanoTime + BatchingEvaluator.LingerNanos)
    val batch = requests.asScala.toVector
    val waiting = batch.collect { case request: Waiting => request }
    if waiting.nonEmpty then evaluateBatch(waiting)
    if !batch.contains(Stop) then evaluateUntilStopped()

  @tailrec
  private def gather(requests: ArrayList[Request], deadline: Long): Unit =
    val _ = queue.drainTo(requests, maxBatch - requests.size)
    val left = deadline - System.nanoTime
    if requests.size < maxBatch && left > 0 && !requests.contains(Stop) then
      Option(queue.poll(left, TimeUnit.NANOSECONDS)).foreach(request => requests.add(request))
      gather(requests, deadline)

  private def evaluateBatch(waiting: Vector[Waiting]): Unit =
    evaluated(waiting.map(_.game)) match
      case Success(evaluations) =>
        waiting.zip(evaluations).foreach((request, evaluation) =>
          request.result.trySuccess(evaluation)
        )
      case Failure(error) => waiting.foreach(_.result.tryFailure(error))

  /** The evaluations of `games` in one call of `evaluator`, counted as a batch. A fatal error
    * comes as the cause of a [[MoveEngineError]], since it would not reach a game through `Await`.
    */
  private def evaluated(games: Vector[Game]): Try[Seq[Evaluation]] =
    batches.increment()
    positions.add(games.length.toLong)
    allCatch.withTry(evaluator.evaluateAll(games)).flatten.flatMap { evaluations =>
      if evaluations.length == games.length then Success(evaluations)
      else Failure(IllegalStateException(s"${evaluations.length} of ${games.length} evaluated"))
    }.recoverWith {
      case error if !NonFatal(error) => Failure(MoveEngineError(error.toString, error))
    }

  private def failWaiting(): Unit =
    val requests = ArrayList[Request]()
    val _ = queue.drainTo(requests)
    requests.asScala.foreach {
      case Waiting(_, result) => val _ = result.tryFailure(BatchingEvaluator.closed)
      case Stop => ()
    }

object BatchingEvaluator:
  /** The name of the thread that evaluates the batches. */
  val ThreadName: String = "batching-evaluator"

  /** How long a batch that is not full waits for more positions after its first: about the engine
    * time of a few simulations, a fraction of a network call (`docs/development.md`).
    */
  val LingerNanos: Long = 200_000L

  /** How long a game waits for its evaluation, and `close` for the batch being evaluated: far
    * above a network call, the first CUDA call of a session (seconds) and a slow CPU batch.
    */
  val EvaluationTimeout: FiniteDuration = 10.minutes

  private sealed trait Request

  /** A position whose search waits for its evaluation. */
  private final case class Waiting(game: Game, result: Promise[Evaluation]) extends Request

  /** Ends the thread that evaluates the batches. */
  private case object Stop extends Request

  private def closed: IllegalStateException =
    IllegalStateException("the batching evaluator is closed")
