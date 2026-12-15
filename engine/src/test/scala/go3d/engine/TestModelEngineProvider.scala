package go3d.engine

import go3d.{Black, Game, Move, Pass}
import go3d.client.{MoveEngine, MoveEngineError, MoveEngineSettings}
import org.junit.jupiter.api.{Assertions, Test}
import org.scalatest.TryValues.*

import java.nio.file.Files
import scala.annotation.tailrec

class TestModelEngineProvider:

  private val settings = MoveEngineSettings(fixtureStore.toString, 4)

  private def errorMessage(strategy: String, game: Game): String =
    val error = MoveEngine.create(strategy, settings, game).failure.exception
    Assertions.assertInstanceOf(classOf[MoveEngineError], error)
    error.getMessage

  @Test def testModelStrategyIsFoundAndPlaysALegalMove(): Unit =
    val game = Game.start(5).success.value
    val move: Move | Pass = MoveEngine.create("model:0", settings, game).success.value
      .move(game).success.value
    Assertions.assertTrue(game.makeMove(move).isSuccess, move.toString)

  @Test def testGameAtTheModelKomiIsPlayed(): Unit =
    val game = Game.start(5, 4.5).success.value
    Assertions.assertTrue(MoveEngine.create("model:0", settings, game).isSuccess)

  @Test def testModelForAnotherSizeIsRefused(): Unit =
    // the fixture, stored where generation 0 of size 7 belongs
    val store = Files.createTempDirectory("models")
    val misplaced = OnnxModel.path(store, 7, 0)
    Files.createDirectories(misplaced.getParent)
    Files.copy(fixtureModelPath, misplaced)
    val game = Game.start(7).success.value
    val error = MoveEngine.create("model:0", MoveEngineSettings(store.toString, 4), game)
      .failure.exception
    Seq(misplaced, misplaced.getParent, misplaced.getParent.getParent, store).foreach(Files.delete)
    Assertions.assertInstanceOf(classOf[MoveEngineError], error)
    Assertions.assertTrue(
      error.getMessage.contains("board_size is 5, expected 7"),
      error.getMessage
    )

  @Test def testMissingGenerationNamesThePath(): Unit =
    val message = errorMessage("model:1", Game.start(5).success.value)
    Assertions.assertTrue(message.contains(OnnxModel.path(fixtureStore, 5, 1).toString), message)

  @Test def testGenerationMustBeANumber(): Unit =
    Assertions.assertTrue(errorMessage("model:x", Game.start(5).success.value).contains("model:x"))
    Assertions.assertTrue(errorMessage("model:-1", Game.start(5).success.value).contains("-1"))

  /** The opening of a game between two seeded model bots, Black of `seed`, White of `seed + 1`. */
  private def seededOpening(seed: Long): Seq[Move | Pass] =
    val start = Game.start(5, 4.5).success.value
    def engine(of: Long) =
      MoveEngine.create("model:0", MoveEngineSettings(fixtureStore.toString, 4, Some(of)), start)
        .success.value
    val (black, white) = (engine(seed), engine(seed + 1))
    @tailrec def play(game: Game): Game =
      if game.moves.length >= SelfPlayGame.openingMoves(5) then game
      else
        val engine = if game.moveColor == Black then black else white
        play(game.makeMove(engine.move(game).success.value).success.value)
    play(start).moves.toList

  @Test def testSeededModelBotsSampleTheirOpeningFromTheSeed(): Unit =
    Assertions.assertEquals(seededOpening(3), seededOpening(3))
    Assertions.assertNotEquals(seededOpening(3), seededOpening(5))

  @Test def testSeededEngineMovesAreThoseOfASearchPlayer(): Unit =
    val game = Game.start(5, 4.5).success.value
    val seeded = MoveEngine.create(
      "model:0",
      MoveEngineSettings(fixtureStore.toString, 4, Some(7L)),
      game
    ).success.value
    val model = OnnxModel.load(fixtureModelPath, 5).success.value
    val expected = SearchPlayer(model, 4).move(game, scala.util.Random(7L)).success.value
    model.close()
    Assertions.assertEquals(expected, seeded.move(game).success.value)
