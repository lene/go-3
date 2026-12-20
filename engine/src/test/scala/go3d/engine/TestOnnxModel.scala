package go3d.engine

import ai.onnxruntime.{OrtEnvironment, OrtException}
import go3d.{Black, Game, Pass}
import go3d.client.MoveEngineError
import org.junit.jupiter.api.{Assertions, Test}
import org.scalatest.TryValues.*

import java.nio.file.Files
import scala.util.Using

class TestOnnxModel:

  // the outputs of the fixture in Python (onnxruntime, go3d_training.encoding)
  private val tolerance = 1e-5

  // a batch against one position at a time on the CPU: about 1e-8 apart
  private val batchTolerance = 1e-6

  private def errorMessage(error: Throwable): String =
    Assertions.assertInstanceOf(classOf[MoveEngineError], error)
    error.getMessage

  @Test def testFixtureFitsTheContract(): Unit =
    Using.resource(OnnxModel.load(fixtureModelPath, 5).success.value) { model =>
      Assertions.assertEquals(4.5, model.komi)
      Assertions.assertEquals(5, model.size)
    }

  @Test def testProbedSessionRunsOnAnEmptyBoard(): Unit =
    val environment = OrtEnvironment.getEnvironment()
    val session = environment.createSession(fixtureModelPath.toString)
    Using.resource(OnnxModel.probed(environment, session, 5).success.value) { probed =>
      Assertions.assertSame(session, probed)
    }

  @Test def testProbedSessionThatFailsIsClosedAndReportsTheFailure(): Unit =
    val environment = OrtEnvironment.getEnvironment()
    // a board of another size than the model's: any failure of a run is the same to the probe
    val session = environment.createSession(fixtureModelPath.toString)
    Assertions.assertTrue(OnnxModel.probed(environment, session, 7).isFailure)

  @Test def testModelOnTheCpuSaysSo(): Unit =
    Using.resource(OnnxModel.load(fixtureModelPath, 5, Device.Cpu).success.value) { model =>
      Assertions.assertEquals(Device.Cpu, model.device)
    }

  @Test def testInferenceOnAnEmptyBoard(): Unit =
    Using.resource(OnnxModel.load(fixtureModelPath, 5).success.value) { model =>
      val evaluation = model.evaluate(Game.start(5).success.value).success.value
      Assertions.assertEquals(126, evaluation.logits.length)
      Assertions.assertTrue(evaluation.value >= -1 && evaluation.value <= 1)
      Assertions.assertEquals(-0.44279834628105164, evaluation.value, tolerance)
      Assertions.assertEquals(0.08938410133123398, evaluation.logits(62).toDouble, tolerance)
      Assertions.assertEquals(0.20072856545448303, evaluation.logits(125).toDouble, tolerance)
    }

  @Test def testInferenceOnTheWorkedExampleMatchesPython(): Unit =
    Using.resource(OnnxModel.load(fixtureModelPath, 5).success.value) { model =>
      val evaluation = model.evaluate(workedExample).success.value
      Assertions.assertEquals(0.08341699093580246, evaluation.logits(62).toDouble, tolerance)
      Assertions.assertEquals(0.19913776218891144, evaluation.logits(125).toDouble, tolerance)
    }

  @Test def testBatchEqualsTheEvaluationsOneByOne(): Unit =
    Using.resource(OnnxModel.load(fixtureModelPath, 5).success.value) { model =>
      val empty = Game.start(5).success.value
      val passed = empty.makeMove(Pass(Black)).success.value
      val games = Seq(empty, workedExample, passed, workedExample)
      val batch = model.evaluateAll(games).success.value
      Assertions.assertEquals(games.length, batch.length)
      // a batch may round differently in the last bits of a float, so batches are not seeded
      games.zip(batch).foreach { (game, batched) =>
        val alone = model.evaluate(game).success.value
        Assertions.assertEquals(alone.value, batched.value, batchTolerance)
        Assertions.assertEquals(alone.logits.length, batched.logits.length)
        alone.logits.zip(batched.logits).foreach((one, other) =>
          Assertions.assertEquals(one, other, batchTolerance.toFloat)
        )
      }
    }

  @Test def testPaddedBatchGivesTheEvaluationsOfTheGamesOnly(): Unit =
    Using.resource(OnnxModel.load(fixtureModelPath, 5).success.value) { model =>
      val games = Seq(Game.start(5).success.value, workedExample, workedExample)
      val plain = model.evaluateIn(games, games.length).success.value
      val padded = model.evaluateIn(games, 8).success.value
      Assertions.assertEquals(games.length, padded.length)
      plain.zip(padded).foreach { (one, other) =>
        Assertions.assertEquals(one.value, other.value, batchTolerance)
        Assertions.assertEquals(one.logits.length, other.logits.length)
        one.logits.zip(other.logits).foreach((a, b) =>
          Assertions.assertEquals(a, b, batchTolerance.toFloat)
        )
      }
    }

  @Test def testPaddedBatchStillRefusesAGameOfAnotherSize(): Unit =
    Using.resource(OnnxModel.load(fixtureModelPath, 5).success.value) { model =>
      Assertions.assertTrue(model.evaluateIn(Seq(Game.start(7).success.value), 4).isFailure)
    }

  @Test def testGpuBatchesComeInFewSizes(): Unit =
    val sizes = (1 to 128).map(OnnxModel.gpuBatch)
    Assertions.assertEquals(
      Seq(1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128),
      sizes.distinct
    )
    // never smaller than the games, and never more than half as large again
    (1 to 128).zip(sizes).foreach { (games, size) =>
      Assertions.assertTrue(size >= games && size < games * 1.5, s"$games games in $size")
    }

  @Test def testEmptyBatchNeedsNoNetwork(): Unit =
    Using.resource(OnnxModel.load(fixtureModelPath, 5).success.value) { model =>
      Assertions.assertEquals(Seq(), model.evaluateAll(Seq()).success.value)
    }

  @Test def testEvaluationThatFailsNamesTheModel(): Unit =
    // a game of size 7 does not fit the input of a model of size 5
    Using.resource(OnnxModel.load(fixtureModelPath, 5).success.value) { model =>
      val error = model.evaluate(Game.start(7).success.value).failure.exception
      val message = errorMessage(error)
      Assertions.assertTrue(message.startsWith(s"model $fixtureModelPath: "), message)
      Assertions.assertNotNull(error.getCause)
    }

  @Test def testModelForAnotherSizeIsRefused(): Unit =
    val message = errorMessage(OnnxModel.load(fixtureModelPath, 7).failure.exception)
    Assertions.assertTrue(message.contains("board_size is 5, expected 7"), message)
    Assertions.assertTrue(message.contains(fixtureModelPath.toString), message)

  @Test def testMissingModelNamesThePath(): Unit =
    val path = OnnxModel.path(fixtureStore, 5, 1)
    Assertions.assertEquals(
      s"no model at $path",
      errorMessage(OnnxModel.load(path, 5).failure.exception)
    )

  @Test def testFileThatIsNoModelIsRefused(): Unit =
    val path = Files.createTempFile("model", ".onnx")
    Files.writeString(path, "not a model")
    val message = errorMessage(OnnxModel.load(path, 5).failure.exception)
    Files.delete(path)
    Assertions.assertTrue(message.contains(path.toString), message)

  @Test def testFileThatIsNoModelKeepsTheErrorOfOnnxRuntime(): Unit =
    val path = Files.createTempFile("model", ".onnx")
    Files.writeString(path, "not a model")
    val error = OnnxModel.load(path, 5).failure.exception
    Files.delete(path)
    Assertions.assertInstanceOf(classOf[OrtException], error.getCause)
    Assertions.assertEquals(s"model $path: ${error.getCause.getMessage}", error.getMessage)

  @Test def testModelForAnotherSizeKeepsTheErrorOfTheContract(): Unit =
    val error = OnnxModel.load(fixtureModelPath, 7).failure.exception
    Assertions.assertInstanceOf(classOf[MoveEngineError], error.getCause)
    Assertions.assertTrue(error.getMessage.endsWith(error.getCause.getMessage), error.getMessage)
