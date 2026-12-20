package go3d.engine

import go3d.{Black, Game, Move, Pass}
import go3d.server.given
import io.circe.Json
import io.circe.parser.parse
import org.junit.jupiter.api.{AfterEach, Assertions, Test}
import org.scalatest.EitherValues.*
import org.scalatest.TryValues.*

import java.io.ByteArrayOutputStream
import java.nio.file.{Files, Path}
import java.util.Comparator
import java.util.concurrent.atomic.AtomicInteger
import scala.jdk.CollectionConverters.*
import scala.util.{Failure, Try, Using}

class TestSelfPlay:

  private val out = Files.createTempDirectory("selfplay")
  private val uniform = FakeEvaluator(Map(), 0.0)
  private val komi = 4.5

  @AfterEach def deleteRecords(): Unit =
    Using.resource(Files.walk(out))(
      _.sorted(Comparator.reverseOrder()).iterator.asScala.foreach(Files.delete)
    )

  /** The files and directories in `dir`. */
  private def entries(dir: Path): List[Path] =
    Using.resource(Files.list(dir))(_.iterator.asScala.toList)

  private def options(seed: Long, games: Int, parallel: Int, outDir: Path): SelfPlayOptions =
    SelfPlayOptions(
      5,
      0,
      games,
      6,
      seed,
      parallel,
      fixtureStore.toString,
      outDir.toString,
      Device.Cpu,
      resume = false
    )

  /** The records of a run, by file name. */
  private def records(options: SelfPlayOptions): Map[String, Json] =
    val dir = SelfPlay.recordDir(options)
    if !Files.isDirectory(dir) then Map()
    else
      entries(dir).map { path =>
        path.getFileName.toString -> parse(Files.readString(path)).value
      }.toMap

  private def played(seed: Long, games: Int, parallel: Int, outDir: Path): Map[String, Json] =
    val run = options(seed, games, parallel, outDir)
    SelfPlay.run(run, uniform, komi).success.value
    records(run)

  private def recordedGame(record: Json): Game = record.hcursor.downField("game").as[Game].value

  private def executed(args: String*): (Int, String, String) =
    val stdout = ByteArrayOutputStream()
    val stderr = ByteArrayOutputStream()
    val code = Console.withOut(stdout)(Console.withErr(stderr)(SelfPlay.execute(args)))
    (code, stdout.toString, stderr.toString)

  @Test def testRecordReplaysToItsWinnerAndScore(): Unit =
    played(1, 2, 1, out).values.foreach { record =>
      val game = recordedGame(record)
      val start = Game.start(5, komi)
      val replayed = game.moves.foldLeft(start)((g, move) => g.flatMap(_.makeMove(move)))
        .success.value
      Assertions.assertTrue(replayed.isOver)
      Assertions.assertEquals(game, replayed)
      val winner = if replayed.winner.contains(Black) then "black" else "white"
      Assertions.assertEquals(winner, record.hcursor.downField("winner").as[String].value)
      val score = record.hcursor.downField("score")
      Assertions.assertEquals(replayed.score(Black), score.downField("black").as[Int].value)
      Assertions.assertEquals(replayed.score(!Black), score.downField("white").as[Int].value)
    }

  @Test def testRecordCarriesTheRulesOfItsGame(): Unit =
    val record = played(1, 1, 1, out).values.head.hcursor
    Assertions.assertEquals(2, record.downField("contract_version").as[Int].value)
    Assertions.assertEquals(5, record.downField("size").as[Int].value)
    Assertions.assertEquals(0, record.downField("generation").as[Int].value)
    Assertions.assertEquals(komi, record.downField("komi").as[Double].value)
    Assertions.assertEquals(komi, record.downField("game").downField("komi").as[Double].value)
    Assertions.assertEquals("area", record.downField("scoring_rule").as[String].value)
    Assertions.assertEquals(6, record.downField("simulations").as[Int].value)
    val seed = SelfPlayRecord.gameSeed(1, 5, 0, 0)
    Assertions.assertEquals(seed, record.downField("seed").as[Long].value)

  @Test def testVisitsOfEveryMoveAreTheSimulationsOverItsLegalActions(): Unit =
    played(2, 1, 1, out).values.foreach { record =>
      val game = recordedGame(record)
      Assertions.assertFalse(record.hcursor.downField("policies").succeeded)
      val visits = record.hcursor.downField("visits").as[Vector[Vector[(Int, Int)]]].value
      val simulations = record.hcursor.downField("simulations").as[Int].value
      Assertions.assertEquals(game.moves.length, visits.length)
      visits.zipWithIndex.foreach { (pairs, index) =>
        val at = s"move $index: $pairs"
        val actions = pairs.map(_._1)
        Assertions.assertEquals(simulations, pairs.map(_._2).sum, at)
        Assertions.assertTrue(pairs.forall(_._2 > 0), at)
        Assertions.assertEquals(actions.sorted.distinct, actions, at)
        Assertions.assertTrue(actions.forall(legalActions(game.atMove(index).success.value)), at)
        Assertions.assertTrue(actions.contains(Encoding.action(game.moves(index), 5)), at)
      }
    }

  @Test def testSameSeedGivesTheSameRecords(): Unit =
    val first = played(3, 2, 1, out.resolve("first"))
    Assertions.assertEquals(2, first.size)
    Assertions.assertEquals(first, played(3, 2, 1, out.resolve("second")))

  @Test def testParallelGamesAreTheGamesOfASequentialRun(): Unit =
    // the fake evaluator is deterministic, unlike a network on a GPU
    Assertions.assertEquals(
      played(3, 3, 1, out.resolve("sequential")),
      played(3, 3, 3, out.resolve("parallel"))
    )

  /** [[uniform]], with a pause per network call, so that the positions of other games gather. */
  private val slowBatches = new Evaluator:
    def evaluate(game: Game): Try[Evaluation] = uniform.evaluate(game)
    override def evaluateAll(games: Seq[Game]): Try[Seq[Evaluation]] =
      Thread.sleep(0, 200_000)
      uniform.evaluateAll(games)

  private def batchingThreads: Int =
    Thread.getAllStackTraces.keySet.asScala.count(_.getName == BatchingEvaluator.ThreadName)

  @Test def testManyGamesInBatchesAreTheGamesOfASequentialRun(): Unit =
    val parallel = options(4, 32, 32, out.resolve("parallel"))
    val summary = SelfPlay.run(parallel, slowBatches, komi).success.value
    Assertions.assertTrue(summary.meanBatch > 1, summary.meanBatch.toString)
    Assertions.assertEquals(played(4, 32, 1, out.resolve("sequential")), records(parallel))

  @Test def testOneGameAtATimeIsABatchOfOne(): Unit =
    val summary = SelfPlay.run(options(1, 2, 1, out), slowBatches, komi).success.value
    Assertions.assertEquals(1.0, summary.meanBatch)

  @Test def testFailedBatchFailsTheRunAndLeavesNoThreadWaiting(): Unit =
    val calls = AtomicInteger()
    val failing = new Evaluator:
      def evaluate(game: Game): Try[Evaluation] = uniform.evaluate(game)
      override def evaluateAll(games: Seq[Game]): Try[Seq[Evaluation]] =
        if calls.incrementAndGet == 20 then Failure(IllegalStateException("network failed"))
        else slowBatches.evaluateAll(games)
    val error = SelfPlay.run(options(1, 8, 8, out), failing, komi).failure.exception
    Assertions.assertEquals("network failed", error.getMessage)
    Assertions.assertEquals(0, batchingThreads)

  @Test def testRunLeavesNoThreadWaiting(): Unit =
    played(1, 4, 4, out)
    Assertions.assertEquals(0, batchingThreads)

  @Test def testOtherSeedsExplore(): Unit =
    def firstMove(seed: Long): Move | Pass =
      recordedGame(played(seed, 1, 1, out.resolve(seed.toString)).values.head).moves.head
    Assertions.assertNotEquals(firstMove(1), firstMove(2))

  @Test def testGameIdOfTheFixtureRecordStaysTheSame(): Unit =
    // training finds the fixture record by this id
    Assertions.assertEquals("1ADMAa", SelfPlayRecord.gameId(fixtureRecordSeed, 5, 0, 0))

  @Test def testGameIdsOfARunDiffer(): Unit =
    val ids = (0 until 1000).map(SelfPlayRecord.gameId(1, 5, 0, _))
    Assertions.assertEquals(ids.length, ids.distinct.length)
    ids.foreach(id => Assertions.assertTrue(go3d.server.IdGenerator.isValidId(id), id))
    Assertions.assertNotEquals(SelfPlayRecord.gameId(1, 5, 0, 0), SelfPlayRecord.gameId(2, 5, 0, 0))

  @Test def testWriterStillWritesTheFixtureRecord(): Unit =
    // training reads the fixture: a change here is a change of the record format
    val run = options(fixtureRecordSeed, 1, 1, out)
    SelfPlay.run(run, fixtureRecordEvaluator, komi).success.value
    val id = SelfPlayRecord.gameId(fixtureRecordSeed, 5, 0, 0)
    val written = SelfPlayRecord.path(SelfPlay.recordDir(run), id)
    val fixture = SelfPlayRecord.path(fixtureRecords.resolve("5").resolve("0"), id)
    val hint = "if the format changed on purpose, update training and the fixture"
    val changed = s"the writer no longer writes $fixture: $hint"
    Assertions.assertEquals(Files.readString(fixture), Files.readString(written), changed)

  @Test def testOpeningMovesAreAnEighthOfTheBoard(): Unit =
    Assertions.assertEquals(15, SelfPlayGame.openingMoves(5))
    Assertions.assertEquals(91, SelfPlayGame.openingMoves(9))

  @Test def testFixtureModelPlaysAndReportsTheTimes(): Unit =
    val args = Seq("--size", "5", "--generation", "0", "--games", "2", "--simulations", "4") ++
      Seq("--parallel", "2", "--model-store", fixtureStore.toString, "--out", out.toString) ++
      Seq("--device", "cpu")
    val (code, report, _) = executed(args*)
    Assertions.assertEquals(0, code, report)
    val written = records(options(1, 2, 2, out))
    Assertions.assertEquals(2, written.size)
    val lines = report.linesIterator.toList
    val run = "size 5, generation 0, 4 simulations on cpu: 2 games, "
    Assertions.assertTrue(lines.exists(_.startsWith(run)), report)
    val time = "time per simulation, summed over the games played at the same time: network ("
    Assertions.assertTrue(lines.exists(l => l.startsWith(time) && l.contains(" µs, engine ")))
    Assertions.assertTrue(lines.exists(_.matches("""Black wins [0-2] of 2 games \(.*%\)""")))
    val batching = """[0-9.]+ games per hour, [12]\.[0-9] positions per network call on average"""
    Assertions.assertTrue(lines.exists(_.matches(batching)), report)
    // the fixture's komi
    written.values.foreach(record =>
      Assertions.assertEquals(4.5, record.hcursor.downField("komi").as[Double].value)
    )

  @Test def testCudaRunNamesTheDeviceOfTheModel(): Unit =
    // CUDA on a machine where its provider loads, else the CPU
    val device = Using.resource(OnnxModel.load(fixtureModelPath, 5, Device.Cuda).success.value)(
      _.device
    )
    val args = Seq("--size", "5", "--generation", "0", "--games", "1", "--simulations", "1") ++
      Seq("--model-store", fixtureStore.toString, "--out", out.toString, "--device", "cuda")
    val (code, report, _) = executed(args*)
    Assertions.assertEquals(0, code, report)
    Assertions.assertTrue(report.contains(s" on ${device.toString.toLowerCase}: "), report)
    Assertions.assertEquals(1, records(options(1, 1, 1, out)).size)

  @Test def testRunDoesNotOverwriteTheRecordsOfAnEarlierRun(): Unit =
    val run = options(1, 2, 1, out)
    val earlier = played(1, 2, 1, out)
    val error = SelfPlay.run(run, uniform, komi).failure.exception
    val first = SelfPlayRecord.path(SelfPlay.recordDir(run), SelfPlayRecord.gameId(1, 5, 0, 0))
    Assertions.assertTrue(error.getMessage.contains(first.toString), error.getMessage)
    Assertions.assertTrue(error.getMessage.contains("--seed"), error.getMessage)
    Assertions.assertTrue(error.getMessage.contains("--resume"), error.getMessage)
    Assertions.assertEquals(earlier, records(run))

  @Test def testResumeFinishesAnInterruptedRunWithTheGamesOfAFullRun(): Unit =
    val full = played(3, 3, 1, out.resolve("full"))
    val interrupted = options(3, 2, 1, out.resolve("interrupted"))
    SelfPlay.run(interrupted, uniform, komi).success.value
    val first = SelfPlayRecord.gameId(3, 5, 0, 0)
    Files.delete(SelfPlayRecord.path(SelfPlay.recordDir(interrupted), first))
    val resumed = interrupted.copy(games = 3, resume = true)
    val summary = SelfPlay.run(resumed, uniform, komi).success.value
    Assertions.assertEquals(2, summary.games.length)
    Assertions.assertEquals(full, records(resumed))

  @Test def testResumeNamesTheGamesItSkips(): Unit =
    played(1, 1, 1, out)
    val stdout = ByteArrayOutputStream()
    val resumed = options(1, 3, 1, out).copy(resume = true)
    Console.withOut(stdout)(SelfPlay.run(resumed, uniform, komi)).success.value
    val lines = stdout.toString.linesIterator.toList
    Assertions.assertEquals("playing 2 of 3 games, 1 recorded already", lines.head)

  @Test def testResumeOfAFinishedRunPlaysNothing(): Unit =
    val earlier = played(1, 2, 1, out)
    val resumed = options(1, 2, 1, out).copy(resume = true)
    Assertions.assertEquals(0, SelfPlay.run(resumed, uniform, komi).success.value.games.length)
    Assertions.assertEquals(earlier, records(resumed))

  /** [[uniform]] until its call number `calls`, which fails, as a run that is killed ends. */
  private def failingAfter(calls: Int): Evaluator =
    val count = AtomicInteger()
    game =>
      if count.incrementAndGet > calls then Failure(IllegalStateException("killed"))
      else uniform.evaluate(game)

  private def movesPath(run: SelfPlayOptions, number: Int): Path =
    SelfPlayRecord.movesPath(SelfPlay.recordDir(run), SelfPlayRecord.gameId(run.seed, 5, 0, number))

  @Test def testResumeGoesOnInTheMiddleOfAGame(): Unit =
    val run = options(1, 1, 1, out)
    SelfPlay.run(run, failingAfter(300), komi).failure
    // the settings of the game and a line for each of its moves
    val saved = Files.readAllLines(movesPath(run, 0)).size - 1
    Assertions.assertTrue(saved > SelfPlayGame.openingMoves(5), saved.toString)
    val stdout = ByteArrayOutputStream()
    val resumed = run.copy(resume = true)
    val summary = Console.withOut(stdout)(SelfPlay.run(resumed, uniform, komi)).success.value
    val goesOn = "1 unfinished games go on from their saved moves"
    Assertions.assertTrue(stdout.toString.linesIterator.contains(goesOn), stdout.toString)
    val record = records(run).values.head
    val game = recordedGame(record)
    Assertions.assertEquals(game.moves.length - saved, summary.moves)
    // the saved moves are those of the game that one run plays
    val whole = played(1, 1, 1, out.resolve("whole")).values.head
    Assertions.assertEquals(
      recordedGame(whole).moves.toVector.take(saved),
      game.moves.toVector.take(saved)
    )
    Assertions.assertEquals(visitsOfMoves(whole).take(saved), visitsOfMoves(record).take(saved))
    Assertions.assertEquals(game.moves.length, visitsOfMoves(record).length)
    visitsOfMoves(record).foreach(pairs => Assertions.assertEquals(6, pairs.map(_._2).sum))
    Assertions.assertTrue(game.isOver)
    Assertions.assertEquals(1, entries(SelfPlay.recordDir(run)).length)

  private def visitsOfMoves(record: Json): Vector[Vector[(Int, Int)]] =
    record.hcursor.downField("visits").as[Vector[Vector[(Int, Int)]]].value

  @Test def testGameThatEndedWithoutItsRecordIsWrittenWithoutPlaying(): Unit =
    val record = played(1, 1, 1, out).values.head
    val run = options(1, 1, 1, out).copy(resume = true)
    val path = movesPath(run, 0)
    val start = Game.start(5, komi).success.value
    val unfinished =
      UnfinishedGame.open(path, start, 6, SelfPlayRecord.gameSeed(1, 5, 0, 0)).success.value
    recordedGame(record).moves.toVector.zip(visitsOfMoves(record)).foreach((move, pairs) =>
      unfinished.save(move, pairs.map(ActionVisits(_, _))).success.value
    )
    Files.delete(SelfPlayRecord.path(SelfPlay.recordDir(run), SelfPlayRecord.gameId(1, 5, 0, 0)))
    SelfPlay.run(run, failingAfter(0), komi).success.value
    Assertions.assertEquals(List(record), records(run).values.toList)

  @Test def testRunWithoutResumeDoesNotOverwriteAnUnfinishedGame(): Unit =
    val run = options(1, 1, 1, out)
    SelfPlay.run(run, failingAfter(100), komi).failure
    val before = Files.readString(movesPath(run, 0))
    val error = SelfPlay.run(run, uniform, komi).failure.exception
    Assertions.assertTrue(error.getMessage.contains(movesPath(run, 0).toString), error.getMessage)
    Assertions.assertEquals(before, Files.readString(movesPath(run, 0)))

  @Test def testRecordsAreWrittenWithoutLeavingTemporaryFiles(): Unit =
    val run = options(1, 2, 1, out)
    SelfPlay.run(run, uniform, komi).success.value
    val names = entries(SelfPlay.recordDir(run)).map(_.getFileName.toString)
    Assertions.assertEquals(2, names.length)
    Assertions.assertTrue(names.forall(name => name.endsWith(".json") && !name.startsWith(".")))

  @Test def testRerunOfTheCommandFailsWithoutWriting(): Unit =
    val earlier = played(1, 1, 1, out)
    val args = Seq("--size", "5", "--generation", "0", "--games", "2", "--simulations", "1") ++
      Seq("--model-store", fixtureStore.toString, "--out", out.toString, "--device", "cpu")
    val (code, _, message) = executed(args*)
    Assertions.assertEquals(Cli.FailureExitCode, code)
    Assertions.assertTrue(message.contains("--out"), message)
    Assertions.assertEquals(earlier, records(options(1, 1, 1, out)))

  @Test def testGameThatFailsFailsTheRun(): Unit =
    val calls = AtomicInteger()
    val failing: Evaluator = game =>
      if calls.incrementAndGet > 50 then Failure(IllegalStateException("network failed"))
      else uniform.evaluate(game)
    val error = SelfPlay.run(options(1, 2, 1, out), failing, komi).failure.exception
    Assertions.assertEquals("network failed", error.getMessage)

  @Test def testLongRunPrintsAboutTwentyProgressLines(): Unit =
    val run = options(1, 40, 1, out).copy(simulations = 1)
    val stdout = ByteArrayOutputStream()
    Console.withOut(stdout)(SelfPlay.run(run, uniform, komi)).success.value
    val progress = stdout.toString.linesIterator.filter(_.endsWith(" games played")).toList
    Assertions.assertEquals((2 to 40 by 2).map(count => s"$count of 40 games played"), progress)

  @Test def testOpeningMovesAreSampledAndTheRestAreTheMostVisited(): Unit =
    val start = Game.start(5, komi).success.value
    val game = SelfPlayGame.play(uniform, start, 10, 1).success.value
    val counts = game.game.moves.toVector.zip(game.visits).map { (move, visits) =>
      (visitsOf(visits, Encoding.action(move, 5)), mostVisits(visits))
    }
    val (opening, rest) = counts.splitAt(SelfPlayGame.openingMoves(5))
    Assertions.assertTrue(rest.nonEmpty)
    rest.foreach((played, most) => Assertions.assertEquals(most, played))
    Assertions.assertTrue(opening.exists((played, most) => played < most), opening.toString)

  @Test def testHelpPrintsTheUsage(): Unit =
    val (code, usage, message) = executed("--help")
    Assertions.assertEquals(0, code)
    Assertions.assertTrue(usage.contains(SelfPlayOptions.Usage), usage)
    Assertions.assertEquals("", message)

  @Test def testMissingModelWritesNoRecords(): Unit =
    val args = Seq("--size", "5", "--generation", "1", "--games", "1") ++
      Seq("--model-store", fixtureStore.toString, "--out", out.toString, "--device", "cpu")
    val (code, _, message) = executed(args*)
    Assertions.assertEquals(Cli.FailureExitCode, code)
    Assertions.assertTrue(message.contains(OnnxModel.path(fixtureStore, 5, 1).toString), message)
    Assertions.assertEquals(List(), entries(out))

  @Test def testModelOfAnotherSizeWritesNoRecords(): Unit =
    // the size-5 fixture, stored where generation 0 of size 7 belongs
    val store = Files.createTempDirectory("models")
    val misplaced = OnnxModel.path(store, 7, 0)
    Files.createDirectories(misplaced.getParent)
    Files.copy(fixtureModelPath, misplaced)
    val args = Seq("--size", "7", "--generation", "0", "--games", "1") ++
      Seq("--model-store", store.toString, "--out", out.toString, "--device", "cpu")
    try
      val (code, _, message) = executed(args*)
      Assertions.assertEquals(Cli.FailureExitCode, code)
      Assertions.assertTrue(message.contains("board_size is 5, expected 7"), message)
      Assertions.assertEquals(List(), entries(out))
    finally
      Seq(misplaced, misplaced.getParent, misplaced.getParent.getParent, store)
        .foreach(Files.delete)

  @Test def testBadOptionWritesNoRecords(): Unit =
    val args = Seq("--size", "5", "--generation", "0", "--games", "0") ++
      Seq("--model-store", fixtureStore.toString, "--out", out.toString)
    val (code, _, message) = executed(args*)
    Assertions.assertEquals(Cli.BadOptionsExitCode, code)
    Assertions.assertTrue(message.contains("Usage"), message)
    Assertions.assertEquals(List(), entries(out))
