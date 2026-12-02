package go3d.engine

import cats.syntax.all.*
import go3d.client.MoveEngineError
import go3d.{Black, Game, Move}
import org.junit.jupiter.api.{Assertions, Test}
import org.scalatest.TryValues.*

import java.util.concurrent.{ConcurrentLinkedQueue, CountDownLatch}
import scala.concurrent.duration.*
import scala.jdk.CollectionConverters.*
import scala.util.{Failure, Success, Try, Using}

class TestBatchingEvaluator:

  /** Eight games with one stone each, at a different point. */
  private val games: Vector[Game] = Vector.tabulate(8) { n =>
    Game.start(5).flatMap(_.makeMove(Move(n % 5 + 1, n / 5 + 1, 1, Black))).success.value
  }

  /** Gives each of [[games]] its index as value, and records the batches it is called with. The
    * first call takes `firstDelay` ms, so that the other positions wait for the next batch; a batch
    * fails if `fails`.
    */
  private class Recording(firstDelay: Long, fails: Seq[Game] => Boolean) extends Evaluator:
    val batches = ConcurrentLinkedQueue[Seq[Game]]()

    def evaluate(game: Game): Try[Evaluation] =
      Success(Evaluation(Vector(), games.indexOf(game).toDouble))

    override def evaluateAll(batch: Seq[Game]): Try[Seq[Evaluation]] =
      if batches.isEmpty then Thread.sleep(firstDelay)
      val _ = batches.add(batch)
      if fails(batch) then Failure(IllegalStateException("network failed"))
      else batch.traverse(evaluate)

    def sizes: List[Int] = batches.asScala.toList.map(_.length)

  /** A [[Recording]] whose batches all succeed. */
  private def succeeding(firstDelay: Long): Recording = Recording(firstDelay, _ => false)

  /** The evaluations of all [[games]] by `batching`, each from a thread of its own at once. */
  private def concurrently(batching: Evaluator): Seq[Try[Evaluation]] =
    Parallel.map(games, games.length)(batching.evaluate)

  private def threadsLeft: Int =
    Thread.getAllStackTraces.keySet.asScala.count(_.getName == BatchingEvaluator.ThreadName)

  @Test def testEachGameGetsItsOwnEvaluation(): Unit =
    Using.resource(BatchingEvaluator(succeeding(100), 8)) { batching =>
      val values = concurrently(batching).map(_.success.value.value)
      Assertions.assertEquals(games.indices.map(_.toDouble), values)
    }

  @Test def testWaitingPositionsAreEvaluatedInOneCall(): Unit =
    val recording = succeeding(200)
    Using.resource(BatchingEvaluator(recording, 8)) { batching =>
      concurrently(batching).foreach(_.success.value)
      Assertions.assertEquals(8, recording.sizes.sum)
      Assertions.assertTrue(recording.sizes.max > 1, recording.sizes.toString)
      Assertions.assertEquals(recording.sizes.length.toLong, batching.calls)
      Assertions.assertEquals(8.0 / recording.sizes.length, batching.meanBatch, 1e-12)
    }

  @Test def testBatchIsAtMostTheMaximum(): Unit =
    val recording = succeeding(200)
    Using.resource(BatchingEvaluator(recording, 3)) { batching =>
      concurrently(batching).foreach(_.success.value)
      Assertions.assertEquals(8, recording.sizes.sum)
      Assertions.assertTrue(recording.sizes.forall(_ <= 3), recording.sizes.toString)
    }

  @Test def testOneGameAtATimeIsABatchOfOne(): Unit =
    val recording = succeeding(0)
    Using.resource(BatchingEvaluator(recording, 8)) { batching =>
      Assertions.assertEquals(0.0, batching.meanBatch)
      games.foreach(game => batching.evaluate(game).success.value)
      Assertions.assertEquals(List.fill(8)(1), recording.sizes)
      Assertions.assertEquals(1.0, batching.meanBatch)
    }

  @Test def testBatchOfAtMostOneIsEvaluatedInTheThreadThatAsks(): Unit =
    val threads = ConcurrentLinkedQueue[String]()
    val inThread = new Evaluator:
      def evaluate(game: Game): Try[Evaluation] =
        val _ = threads.add(Thread.currentThread.getName)
        Success(Evaluation(Vector(), 0.0))
    Using.resource(BatchingEvaluator(inThread, 1)) { batching =>
      batching.evaluate(games(0)).success.value
      Assertions.assertEquals(List(Thread.currentThread.getName), threads.asScala.toList)
      Assertions.assertEquals(1L, batching.calls)
    }

  @Test def testBatchOfAtMostOneFailsWithTheErrorOfTheEvaluator(): Unit =
    val recording = Recording(0, _ => true)
    Using.resource(BatchingEvaluator(recording, 1)) { batching =>
      val message = batching.evaluate(games(0)).failure.exception.getMessage
      Assertions.assertEquals("network failed", message)
    }

  @Test def testFailedBatchFailsEveryPositionInItAndNoOther(): Unit =
    val failing = games(3)
    val recording = Recording(200, _.contains(failing))
    Using.resource(BatchingEvaluator(recording, 8)) { batching =>
      val results = concurrently(batching)
      val inFailedBatch = recording.batches.asScala.filter(_.contains(failing)).flatten.toSet
      games.zip(results).foreach { (game, result) =>
        if inFailedBatch.contains(game) then
          Assertions.assertEquals("network failed", result.failure.exception.getMessage)
        else result.success.value
      }
      // the batching goes on after a failure
      Assertions.assertTrue(batching.evaluate(games(0)).isSuccess)
    }

  @SuppressWarnings(Array("org.wartremover.warts.Throw"))
  private def throwing(error: Throwable): Evaluator = _ => throw error

  @Test def testEvaluatorThatThrowsFailsTheBatchWithItsError(): Unit =
    val error = IllegalStateException("network threw")
    Using.resource(BatchingEvaluator(throwing(error), 8)) { batching =>
      concurrently(batching).foreach(result =>
        Assertions.assertSame(error, result.failure.exception)
      )
    }

  @Test def testFatalErrorOfTheEvaluatorFailsTheBatchWithItAsTheCause(): Unit =
    // e.g. a native library of ONNX Runtime that does not load
    val error = UnsatisfiedLinkError("no CUDA")
    Using.resource(BatchingEvaluator(throwing(error), 8)) { batching =>
      concurrently(batching).foreach { result =>
        val failure = result.failure.exception
        Assertions.assertInstanceOf(classOf[MoveEngineError], failure)
        Assertions.assertSame(error, failure.getCause)
        Assertions.assertTrue(failure.getMessage.contains("no CUDA"), failure.getMessage)
      }
    }

  @Test def testEvaluationsOfAnotherCountFailTheBatch(): Unit =
    val dropsOne = new Evaluator:
      def evaluate(game: Game): Try[Evaluation] = Success(Evaluation(Vector(), 0.0))
      override def evaluateAll(batch: Seq[Game]): Try[Seq[Evaluation]] =
        batch.drop(1).traverse(evaluate)
    Using.resource(BatchingEvaluator(dropsOne, 8)) { batching =>
      val message = batching.evaluate(games(0)).failure.exception.getMessage
      Assertions.assertEquals("0 of 1 evaluated", message)
    }

  @Test def testClosedEvaluatorFailsAtOnce(): Unit =
    val batching = BatchingEvaluator(succeeding(0), 8)
    batching.close()
    val message = batching.evaluate(games(0)).failure.exception.getMessage
    Assertions.assertTrue(message.contains("closed"), message)
    batching.close()

  @Test def testCloseEndsTheThread(): Unit =
    Using.resource(BatchingEvaluator(succeeding(0), 8))(_.evaluate(games(0)).success.value)
    Assertions.assertEquals(0, threadsLeft)

  @Test def testNetworkThatNeverAnswersFailsTheWaitingGameAndCloseReturns(): Unit =
    val release = CountDownLatch(1)
    val hanging = new Evaluator:
      def evaluate(game: Game): Try[Evaluation] = Success(Evaluation(Vector(), 0.0))
      override def evaluateAll(batch: Seq[Game]): Try[Seq[Evaluation]] =
        release.await()
        batch.traverse(evaluate)
    val timeout = 200.millis
    try
      val batching = BatchingEvaluator(hanging, 8, timeout)
      val failure = batching.evaluate(games(0)).failure.exception
      Assertions.assertInstanceOf(classOf[MoveEngineError], failure)
      Assertions.assertTrue(failure.getMessage.contains("no evaluation within"), failure.getMessage)
      val started = System.nanoTime
      batching.close()
      Assertions.assertTrue(System.nanoTime - started < 2 * timeout.toNanos, "close waited")
    finally
      release.countDown()
      // the thread left behind ends with its batch: other tests count the threads
      val deadline = System.nanoTime + 5.seconds.toNanos
      while threadsLeft > 0 && System.nanoTime < deadline do Thread.sleep(10)
