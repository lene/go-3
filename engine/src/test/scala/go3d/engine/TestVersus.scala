package go3d.engine

import go3d.client.SetStrategy
import go3d.{Black, Game, Move, Pass, Position}
import io.circe.Json
import io.circe.parser.parse
import org.junit.jupiter.api.{AfterEach, Assertions, Test}
import org.scalatest.EitherValues.*
import org.scalatest.TryValues.*

import java.io.ByteArrayOutputStream
import java.nio.file.{Files, Path}
import java.util.Comparator
import scala.jdk.CollectionConverters.*
import scala.util.{Random, Success, Using}

class TestVersus:

  private val store = Files.createTempDirectory("versus")
  private val komi = 4.5
  private val pass = Encoding.actionCount(5) - 1

  @AfterEach def deleteStore(): Unit =
    Using.resource(Files.walk(store))(
      _.sorted(Comparator.reverseOrder()).iterator.asScala.foreach(Files.delete)
    )

  /** With one simulation the search plays the action of the highest prior, as in [[TestMatch]]. */
  private def evaluator(logit: (Game, Position) => Float): Evaluator = game =>
    val logits = IndexedSeq.tabulate(Encoding.actionCount(game.size)) { action =>
      if action == pass then -10f else logit(game, Encoding.position(action, game.size))
    }
    Success(Evaluation(logits, 0.0))

  /** Fills the board in the action order. */
  private val filler = evaluator((_, _) => 0f)

  /** Plays next to the most stones of the opponent: it wins against [[filler]] in either colour. */
  private val attacker = evaluator((game, position) =>
    game.goban.neighbors(position).count(game.at(_) == !game.moveColor).toFloat
  )

  private val bot: Opponent.Strategies = Opponent.Strategies(Seq("closestToCenter"))

  private def options(opponent: Opponent, games: Int): VersusOptions =
    VersusOptions(5, 2, None, opponent, games, 1, 1L, 1, store.toString, Device.Cpu)

  private def logLines(dir: Path): List[Json] =
    val log = Versus.logPath(dir, 5)
    if !Files.exists(log) then List()
    else Files.readAllLines(log).asScala.toList.map(parse(_).value)

  private def field[A: io.circe.Decoder](line: Json, name: String): A =
    line.hcursor.downField(name).as[A].value

  private def executed(args: String*): (Int, String, String) =
    val stdout = ByteArrayOutputStream()
    val stderr = ByteArrayOutputStream()
    val code = Console.withOut(stdout)(Console.withErr(stderr)(Versus.execute(args)))
    (code, stdout.toString, stderr.toString)

  /** Generations `generations` of size 5 in `dir`, each a copy of the fixture model. */
  private def withFixtureModels(dir: Path, generations: Int*): Unit =
    generations.map(OnnxModel.path(dir, 5, _)).foreach { path =>
      val _ = Files.createDirectories(path.getParent)
      Files.copy(fixtureModelPath, path)
    }

  private def args(dir: Path, extra: String*): Seq[String] =
    Seq("--size", "5", "--model-store", dir.toString, "--device", "cpu", "--simulations", "2") ++
      extra

  private val gamesFlag = "--games"

  /** The arguments of a test match in `dir` of `generation` against `opponent`. */
  private def versus(dir: Path, generation: Int, opponent: String, extra: String*): Seq[String] =
    args(dir, Seq("--generation", generation.toString, "--opponent", opponent) ++ extra*)

  @Test def testStrategyPlayerPlaysAMoveThatItsStrategiesKeep(): Unit =
    val start = Game.start(5, komi).success.value
    // the centre is the one point closest to the centre
    Assertions.assertEquals(
      Move(3, 3, 3, Black),
      StrategyPlayer(Seq("closestToCenter")).move(start, Random(1L)).success.value
    )

  @Test def testStrategyPlayerPicksUniformlyWithTheGamesRandom(): Unit =
    val start = Game.start(5, komi).success.value
    val player = StrategyPlayer(Seq("random"))
    def moves(seed: Long) =
      val random = Random(seed)
      (0 until 5).map(_ => player.move(start, random).success.value)
    Assertions.assertEquals(moves(3), moves(3))
    Assertions.assertNotEquals(moves(3), moves(4))

  @Test def testStrategyPlayerPassesOnlyWhenNoMoveIsLeft(): Unit =
    val names = Seq("closestToCenter", "random")
    val start = Game.start(5, komi).success.value
    val game = MatchGame.play(StrategyPlayer(names), StrategyPlayer(names), start, 7L).success.value
    Assertions.assertTrue(game.isOver)
    game.moves.zipWithIndex.foreach { (move, index) =>
      val before = game.atMove(index).success.value
      val possible = before.possibleMoves(before.moveColor)
      move match
        case _: Pass => Assertions.assertEquals(Seq(), possible, s"move $index")
        case stone: Move =>
          val kept = SetStrategy(5, names.toArray).narrowDown(possible, before).success.value
          Assertions.assertTrue(kept.contains(stone.position), s"move $index")
    }

  @Test def testUnknownStrategyFailsBeforeAGameIsPlayed(): Unit =
    val unknown: Opponent.Strategies = Opponent.Strategies(Seq("closestToCenter", "cheat"))
    val error = Versus.run(
      options(unknown, 2),
      store,
      filler,
      Rival.Bot(unknown.names),
      komi
    ).failure.exception
    Assertions.assertTrue(error.getMessage.contains("cheat"), error.getMessage)
    Assertions.assertEquals(List(), logLines(store))

  @Test def testEachSideIsBlackInHalfTheGames(): Unit =
    val opponent = Opponent.Generation(0)
    val outcome =
      Versus.run(options(opponent, 4), store, attacker, Rival.Model(filler), komi).success.value
    Assertions.assertEquals(4, outcome.result.wins)
    Assertions.assertEquals(2, outcome.result.winsAsBlack)
    Assertions.assertEquals(2, outcome.result.winsAsWhite)
    Assertions.assertEquals(
      Seq(true, false, true, false),
      outcome.result.games.map(_.candidateIsBlack)
    )

  @Test def testLogLineCarriesTheTestMatch(): Unit =
    val outcome =
      Versus.run(options(bot, 2), store, filler, Rival.Bot(bot.names), komi).success.value
    val line = logLines(store) match
      case List(only) => only
      case lines => Assertions.fail(lines.toString)
    Assertions.assertEquals(5, field[Int](line, "size"))
    Assertions.assertEquals(2, field[Int](line, "player"))
    Assertions.assertEquals(
      "closestToCenter",
      line.hcursor.downField("opponent").downField("strategy").as[String].value
    )
    Assertions.assertEquals(2, field[Int](line, "games"))
    Assertions.assertEquals(1, field[Int](line, "simulations"))
    Assertions.assertEquals(1L, field[Long](line, "seed"))
    Assertions.assertEquals(komi, field[Double](line, "komi"))
    Assertions.assertEquals(outcome.result.wins, field[Int](line, "wins"))
    Assertions.assertEquals(outcome.result.winsAsBlack, field[Int](line, "wins_as_black"))
    Assertions.assertEquals(outcome.result.winsAsWhite, field[Int](line, "wins_as_white"))
    Assertions.assertEquals("engine", field[String](line, "played"))
    Assertions.assertEquals(List[String](), field[List[String]](line, "game_ids"))
    Assertions.assertTrue(field[Double](line, "duration_seconds") >= 0)
    Assertions.assertTrue(field[String](line, "finished").endsWith("Z"))
    val keys = line.asObject.map(_.keys.toList).getOrElse(List())
    val expected = List("size", "player", "opponent", "games", "simulations", "seed", "komi") ++
      List("wins", "wins_as_black", "wins_as_white", "played", "game_ids") ++
      List("duration_seconds", "finished")
    Assertions.assertEquals(expected, keys)

  @Test def testGenerationOpponentIsLoggedAsAGeneration(): Unit =
    val opponent = Opponent.Generation(0)
    val _ =
      Versus.run(options(opponent, 2), store, attacker, Rival.Model(filler), komi).success.value
    val line = logLines(store).head
    Assertions.assertEquals(
      0,
      line.hcursor.downField("opponent").downField("generation").as[Int].value
    )

  @Test def testEachTestMatchAppendsALineAndNeverTheMatchLog(): Unit =
    val _ = Versus.run(options(bot, 2), store, filler, Rival.Bot(bot.names), komi).success.value
    val _ = Versus.run(options(bot, 2), store, attacker, Rival.Bot(bot.names), komi).success.value
    Assertions.assertEquals(2, logLines(store).length)
    Assertions.assertFalse(Files.exists(Match.logPath(store, 5)))

  @Test def testGameThatFailsLogsNothing(): Unit =
    val failing: Evaluator = _ => scala.util.Failure(IllegalStateException("network failed"))
    val error =
      Versus.run(options(bot, 2), store, failing, Rival.Bot(bot.names), komi).failure.exception
    Assertions.assertEquals("network failed", error.getMessage)
    Assertions.assertEquals(List(), logLines(store))

  @Test def testGameSeedsDifferFromThoseOfAPromotionMatch(): Unit =
    val versus = (0 until 10).map(Versus.gameSeed(options(bot, 10), _))
    val matchOptions = MatchOptions(5, 2, 10, 1, 5, 1L, 1, store.toString, Device.Cpu, false, None)
    val promotion = (0 until 10).map(Match.gameSeed(matchOptions, _))
    Assertions.assertEquals(10, versus.distinct.length)
    Assertions.assertTrue(versus.intersect(promotion).isEmpty)
    val other = (0 until 10).map(Versus.gameSeed(options(Opponent.Generation(0), 10), _))
    Assertions.assertTrue(versus.intersect(other).isEmpty)

  @Test def testFixtureModelPlaysABotAndReportsIt(): Unit =
    withFixtureModels(store, 0)
    val (code, report, error) =
      executed(versus(store, 0, "closestToCenter", gamesFlag, "2")*)
    Assertions.assertEquals(0, code, error)
    val line = logLines(store).head
    val wins = field[Int](line, "wins")
    Assertions.assertTrue(report.contains(s"player won $wins of 2 games: "), report)
    Assertions.assertTrue(report.contains(" of 1 as Black, "), report)
    Assertions.assertTrue(report.contains("komi 4.5, the player's"), report)
    Assertions.assertTrue(report.contains(Versus.logPath(store, 5).toString), report)

  @Test def testFixtureModelsPlayEachOther(): Unit =
    withFixtureModels(store, 0, 1)
    val (code, report, error) =
      executed(versus(store, 1, "0", gamesFlag, "2")*)
    Assertions.assertEquals(0, code, error)
    Assertions.assertTrue(report.contains("generation 1 against generation 0 of size 5"), report)
    Assertions.assertEquals(1, logLines(store).length)

  @Test def testRejectedCandidatePlaysAndIsLoggedWithItsAttempt(): Unit =
    withFixtureModels(store, 0)
    val rejected = Match.rejectedDir(store, 5, 2, 3)
    val _ = Files.createDirectories(rejected)
    val _ = Files.copy(fixtureModelPath, rejected.resolve(OnnxModel.FileName))
    val (code, report, error) =
      executed(versus(store, 2, "0", gamesFlag, "2", "--attempt", "3")*)
    Assertions.assertEquals(0, code, error)
    Assertions.assertTrue(report.contains("candidate 2-3 against generation 0 of size 5"), report)
    val line = logLines(store).head
    Assertions.assertEquals(2, field[Int](line, "player"))
    Assertions.assertEquals(3, field[Int](line, "attempt"))
    Assertions.assertTrue(Files.exists(rejected.resolve(OnnxModel.FileName)))

  @Test def testSameSeedGivesTheSameTestMatchOnTheCpu(): Unit =
    val stores = Seq("first", "second").map(store.resolve)
    stores.foreach(withFixtureModels(_, 0))
    val results = stores.map { dir =>
      val (code, _, error) = executed(
        versus(dir, 0, "random", gamesFlag, "4", "--parallel", "1")*
      )
      Assertions.assertEquals(0, code, error)
      logLines(dir).head.mapObject(_.remove("duration_seconds").remove("finished"))
    }
    Assertions.assertEquals(results.head, results.last)

  @Test def testGenerationNotInTheStoreExitsWithoutPlaying(): Unit =
    withFixtureModels(store, 0)
    val (code, _, error) = executed(versus(store, 0, "3")*)
    Assertions.assertEquals(Cli.FailureExitCode, code)
    Assertions.assertTrue(error.contains(OnnxModel.path(store, 5, 3).toString), error)
    Assertions.assertEquals(List(), logLines(store))
    val (missing, _, playerError) = executed(versus(store, 2, "0")*)
    Assertions.assertEquals(Cli.FailureExitCode, missing)
    Assertions.assertTrue(playerError.contains(OnnxModel.path(store, 5, 2).toString), playerError)

  @Test def testBadOptionExitsWithTheUsage(): Unit =
    val (code, _, error) = executed(versus(store, 0, "0")*)
    Assertions.assertEquals(Cli.BadOptionsExitCode, code)
    Assertions.assertTrue(error.contains("Usage"), error)

  @Test def testHelpPrintsTheUsage(): Unit =
    val (code, usage, error) = executed("--help")
    Assertions.assertEquals(0, code)
    Assertions.assertTrue(usage.contains(VersusOptions.Usage), usage)
    Assertions.assertEquals("", error)

  @Test def testWhiteWinsAreThoseOfTheGamesThePlayerIsWhite(): Unit =
    // the attacker as the opponent beats the filler in every game, whatever its colour
    val outcome =
      Versus.run(options(Opponent.Generation(0), 2), store, filler, Rival.Model(attacker), komi)
        .success.value
    Assertions.assertEquals(0, outcome.result.wins)
    Assertions.assertEquals(0, outcome.result.winsAsBlack)
    Assertions.assertEquals(0, outcome.result.winsAsWhite)
    Assertions.assertEquals(Seq(true, false), outcome.result.games.map(_.candidateIsBlack))

  @Test def testEveryGameStartsAtTheKomiGiven(): Unit =
    val komis = java.util.concurrent.ConcurrentLinkedQueue[Double]()
    val recording: Evaluator = game =>
      val _ = komis.add(game.komi)
      filler.evaluate(game)
    val otherKomi = 6.5
    val _ =
      Versus.run(
        options(Opponent.Generation(0), 4),
        store,
        recording,
        Rival.Model(recording),
        otherKomi
      )
        .success.value
    Assertions.assertFalse(komis.isEmpty)
    Assertions.assertTrue(komis.asScala.forall(_ == otherKomi), komis.toString)
    Assertions.assertEquals(otherKomi, logLines(store).head.hcursor.get[Double]("komi").value)

  @Test def testReportGivesTheBatchesOfAGenerationOpponentOnly(): Unit =
    val outcome = VersusOutcome(MatchResult(Seq()), 0L, MeanBatches(1.5, 2.5))
    val versusGeneration =
      outcome.report(options(Opponent.Generation(0), 2), store, Device.Cpu, komi)
    Assertions.assertTrue(
      versusGeneration.contains("positions per network call: 1.5 player, 2.5 opponent"),
      versusGeneration
    )
    val versusBot = outcome.report(options(bot, 2), store, Device.Cpu, komi)
    Assertions.assertTrue(versusBot.contains("positions per network call: 1.5 player\n"), versusBot)
