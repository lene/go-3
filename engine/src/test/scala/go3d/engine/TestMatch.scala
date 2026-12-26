package go3d.engine

import go3d.{Black, Game, Position, White}
import io.circe.Json
import io.circe.parser.parse
import org.junit.jupiter.api.{AfterEach, Assertions, Test}
import org.scalatest.EitherValues.*
import org.scalatest.TryValues.*

import java.io.ByteArrayOutputStream
import java.nio.file.{Files, Path, StandardOpenOption}
import java.util.Comparator
import java.util.concurrent.atomic.AtomicInteger
import scala.jdk.CollectionConverters.*
import scala.util.{Failure, Success, Try, Using}

class TestMatch:

  private val store = Files.createTempDirectory("match")
  private val komi = 4.5
  private val pass = Encoding.actionCount(5) - 1

  @AfterEach def deleteStore(): Unit =
    Using.resource(Files.walk(store))(
      _.sorted(Comparator.reverseOrder()).iterator.asScala.foreach(Files.delete)
    )

  /** With one simulation the search plays the action of the highest prior: for these evaluators
    * the first legal stone of the action order among those of the highest `logit`. The pass has
    * the lowest logit, and the search offers it only late in a game anyway.
    */
  private def evaluator(logit: (Game, Position) => Float): Evaluator = game =>
    val logits = IndexedSeq.tabulate(Encoding.actionCount(game.size)) { action =>
      if action == pass then -10f else logit(game, Encoding.position(action, game.size))
    }
    Success(Evaluation(logits, 0.0))

  /** Fills the board in the action order. */
  private val filler = evaluator((_, _) => 0f)

  /** Plays next to the most stones of the opponent, so it wins against [[filler]] in either
    * colour.
    */
  private val attacker = evaluator((game, position) =>
    game.goban.neighbors(position).count(game.at(_) == !game.moveColor).toFloat
  )

  /** Attacks as Black and fills as White: Black wins every game it plays itself. */
  private val blackAttacks: Evaluator = game =>
    (if game.moveColor == Black then attacker else filler).evaluate(game)

  private def candidateDir: Path = OnnxModel.candidateDir(store, 5, 1)
  private def promotedDir: Path = OnnxModel.generationDir(store, 5, 1)

  /** A store with generation 0 and a candidate for generation 1, as files without models. */
  private def withModels(): Unit =
    Files.createDirectories(OnnxModel.generationDir(store, 5, 0))
    Files.createDirectories(candidateDir)
    Files.writeString(candidateDir.resolve(OnnxModel.FileName), "candidate")

  /** A store with copies of the fixture model as generation 0 and as the candidate. */
  private def withFixtureModels(dir: Path): Unit =
    Seq(OnnxModel.path(dir, 5, 0), OnnxModel.candidatePath(dir, 5, 1)).foreach { path =>
      Files.createDirectories(path.getParent)
      Files.copy(fixtureModelPath, path)
    }

  /** With threshold 0 a match goes on to its last game unless the candidate wins over 60%. */
  private def options(games: Int, threshold: Int): MatchOptions =
    MatchOptions(5, 1, games, 1, threshold, 1L, 1, store.toString, Device.Cpu, false, None)

  private def logLines(dir: Path): List[Json] =
    val log = Match.logPath(dir, 5)
    if !Files.exists(log) then List()
    else Files.readAllLines(log).asScala.toList.map(parse(_).value)

  private def onlyLine(dir: Path): Json =
    val lines = logLines(dir)
    Assertions.assertEquals(1, lines.length, lines.toString)
    lines.head

  /** The files of `dir` and their content, by path relative to `dir`. */
  private def snapshot(dir: Path): Map[String, Seq[Byte]] =
    Using.resource(Files.walk(dir))(_.iterator.asScala.toList)
      .filter(Files.isRegularFile(_))
      .map(path => dir.relativize(path).toString -> Files.readAllBytes(path).toSeq)
      .toMap

  private def executed(args: String*): (Int, String, String) =
    val stdout = ByteArrayOutputStream()
    val stderr = ByteArrayOutputStream()
    val code = Console.withOut(stdout)(Console.withErr(stderr)(Match.execute(args)))
    (code, stdout.toString, stderr.toString)

  private def args(dir: Path, extra: String*): Seq[String] =
    Seq("--size", "5", "--generation", "1", "--model-store", dir.toString, "--device", "cpu") ++
      extra

  /** The arguments of a quick match of `games` games, promoted with more than `threshold` wins. */
  private def quick(dir: Path, games: Int, threshold: Int, extra: String*): Seq[String] =
    args(dir, "--games", s"$games", "--simulations", "2", "--threshold", s"$threshold") ++ extra

  private def field[A: io.circe.Decoder](line: Json, name: String): A =
    line.hcursor.downField(name).as[A].value

  @Test def testCandidateThatWinsMoreThanTheThresholdIsPromoted(): Unit =
    withModels()
    val outcome = Match.run(options(4, 1), store, blackAttacks, blackAttacks, komi).success.value
    val result = outcome.result
    Assertions.assertEquals((2, 2, 0), (result.wins, result.winsAsBlack, result.winsAsWhite))
    Assertions.assertTrue(outcome.promoted)
    Assertions.assertFalse(Files.exists(candidateDir))
    Assertions.assertEquals("candidate", Files.readString(promotedDir.resolve(OnnxModel.FileName)))
    val line = onlyLine(store)
    Assertions.assertTrue(field[Boolean](line, "promoted"))
    Assertions.assertEquals("5/1", field[String](line, "moved_to"))

  @Test def testCandidateThatWinsTheThresholdIsSetAside(): Unit =
    withModels()
    val outcome = Match.run(options(4, 2), store, blackAttacks, blackAttacks, komi).success.value
    Assertions.assertFalse(outcome.promoted)
    Assertions.assertFalse(Files.exists(candidateDir))
    Assertions.assertFalse(Files.exists(promotedDir))
    val rejected = Match.rejectedDir(store, 5, 1, 1)
    Assertions.assertEquals("candidate", Files.readString(rejected.resolve(OnnxModel.FileName)))
    val line = onlyLine(store)
    Assertions.assertFalse(field[Boolean](line, "promoted"))
    Assertions.assertEquals("5/rejected/1-1", field[String](line, "moved_to"))

  @Test def testLogLineCarriesTheMatch(): Unit =
    withModels()
    Match.run(options(4, 1).copy(seed = 7), store, attacker, filler, komi).success.value
    val line = onlyLine(store)
    val expected = Seq(
      "size" -> 5,
      "generation" -> 1,
      "opponent" -> 0,
      "attempt" -> 1,
      "games" -> 3,
      "planned_games" -> 4,
      "simulations" -> 1,
      "threshold" -> 1,
      "seed" -> 7,
      "candidate_wins" -> 3,
      "candidate_wins_as_black" -> 2,
      "candidate_wins_as_white" -> 1
    )
    expected.foreach((name, value) => Assertions.assertEquals(value, field[Int](line, name), name))
    Assertions.assertEquals(komi, field[Double](line, "komi"))
    Assertions.assertTrue(field[Double](line, "duration_seconds") >= 0)
    Assertions.assertTrue(field[String](line, "finished").nonEmpty)

  @Test def testCandidateThatLosesEveryGameWinsNone(): Unit =
    withModels()
    val outcome = Match.run(options(4, 0), store, filler, attacker, komi).success.value
    Assertions.assertEquals(0, outcome.result.wins)
    Assertions.assertFalse(outcome.promoted)

  @Test def testEachRejectionIsTheNextAttemptAndKeepsTheLog(): Unit =
    withModels()
    Match.run(options(4, 2), store, blackAttacks, blackAttacks, komi).success.value
    val first = Files.readString(Match.logPath(store, 5))
    Files.createDirectories(candidateDir)
    Match.run(options(4, 2), store, blackAttacks, blackAttacks, komi).success.value
    Assertions.assertTrue(Files.isDirectory(Match.rejectedDir(store, 5, 1, 1)))
    Assertions.assertTrue(Files.isDirectory(Match.rejectedDir(store, 5, 1, 2)))
    Assertions.assertTrue(Files.readString(Match.logPath(store, 5)).startsWith(first))
    Assertions.assertEquals(List(1, 2), logLines(store).map(field[Int](_, "attempt")))

  @Test def testPromotedGenerationIsNotPlayedAgain(): Unit =
    withModels()
    Files.createDirectories(promotedDir)
    val calls = AtomicInteger()
    val counting: Evaluator = game =>
      calls.incrementAndGet
      filler.evaluate(game)
    val before = snapshot(store)
    val error = Match.run(options(4, 1), store, counting, counting, komi).failure.exception
    Assertions.assertTrue(error.getMessage.contains(promotedDir.toString), error.getMessage)
    Assertions.assertEquals(0, calls.get)
    Assertions.assertEquals(before, snapshot(store))

  @Test def testMissingCandidateIsNotPlayed(): Unit =
    Files.createDirectories(OnnxModel.generationDir(store, 5, 0))
    val error = Match.run(options(4, 1), store, attacker, filler, komi).failure.exception
    Assertions.assertTrue(error.getMessage.contains(candidateDir.toString), error.getMessage)
    Assertions.assertEquals(List(), logLines(store))

  @Test def testEachEvaluatorPlaysItsColour(): Unit =
    val start = Game.start(5, komi).success.value
    Assertions.assertEquals(
      Some(Black),
      MatchGame.play(attacker, filler, start, 1, 1L).success.value.winner
    )
    Assertions.assertEquals(
      Some(White),
      MatchGame.play(filler, attacker, start, 1, 1L).success.value.winner
    )

  /** Black prefers the centre, White follows the uniform priors. */
  private val centreBlack = FakeEvaluator(Map(62 -> 2f), 0.0)
  private val uniformWhite = FakeEvaluator(Map(), 0.0)

  private def searchOf(game: Game, simulations: Int): Search =
    Search(if game.moveColor == Black then centreBlack else uniformWhite, simulations)

  @Test def testMovesAfterTheOpeningAreThoseOfPlay(): Unit =
    val start = Game.start(5, komi).success.value
    val game = MatchGame.play(centreBlack, uniformWhite, start, 8, 5L).success.value
    val opening = SelfPlayGame.openingMoves(5)
    Assertions.assertTrue(game.moves.length > opening, game.moves.length.toString)
    (opening until game.moves.length).foreach { index =>
      val before = game.atMove(index).success.value
      val played = searchOf(before, 8).move(before).success.value
      Assertions.assertEquals(played, game.moves(index), s"move $index")
    }

  @Test def testOpeningMovesAreSampledWithoutNoise(): Unit =
    // the same random generator, drawn only by the visit sampling: noise would draw from it too
    val start = Game.start(5, komi).success.value
    val game = MatchGame.play(centreBlack, uniformWhite, start, 8, 5L).success.value
    val random = scala.util.Random(5L)
    (0 until SelfPlayGame.openingMoves(5)).foreach { index =>
      val before = game.atMove(index).success.value
      val sampled = searchOf(before, 8)
        .selfPlayMove(before, random, sample = true, noise = false).success.value.move
      Assertions.assertEquals(sampled, game.moves(index), s"move $index")
    }

  /** `evaluator`, with a pause per network call, so that the positions of other games gather. */
  private def slow(evaluator: Evaluator): Evaluator = new Evaluator:
    def evaluate(game: Game): Try[Evaluation] = evaluator.evaluate(game)
    override def evaluateAll(games: Seq[Game]): Try[Seq[Evaluation]] =
      Thread.sleep(0, 200_000)
      evaluator.evaluateAll(games)

  @Test def testGamesInBatchesAreTheGamesOfASequentialMatch(): Unit =
    val centre = FakeEvaluator(Map(62 -> 2f), 0.0)
    val uniform = FakeEvaluator(Map(), 0.0)
    def outcome(dir: Path, parallel: Int, candidate: Evaluator, opponent: Evaluator) =
      Files.createDirectories(OnnxModel.generationDir(dir, 5, 0))
      Files.createDirectories(OnnxModel.candidateDir(dir, 5, 1))
      val match8 = options(8, 0).copy(simulations = 4, parallel = parallel)
      Match.run(match8, dir, candidate, opponent, komi).success.value
    val sequential = outcome(store.resolve("sequential"), 1, uniform, centre)
    val parallel = outcome(store.resolve("parallel"), 8, slow(uniform), slow(centre))
    Assertions.assertEquals(8, sequential.result.games.length)
    Assertions.assertEquals(sequential.result, parallel.result)
    Assertions.assertEquals(MeanBatches(1.0, 1.0), sequential.batches)
    Assertions.assertTrue(parallel.batches.candidate > 1, parallel.batches.toString)
    Assertions.assertTrue(parallel.batches.opponent > 1, parallel.batches.toString)

  @Test def testReportGivesTheBatchesOfTheCandidateAndOfTheOpponent(): Unit =
    val outcome =
      MatchOutcome(MatchResult(Seq()), 0, true, 1, promotedDir, 0L, MeanBatches(1.5, 2.5))
    val report = outcome.report(options(4, 1), store, Device.Cpu, komi, komi, komi)
    val batching = "positions per network call: 1.5 candidate, 2.5 opponent"
    Assertions.assertTrue(report.linesIterator.exists(_.endsWith(batching)), report)

  /** [[filler]] until its call number `calls`, which fails, as a match that is killed ends. */
  private def failingAfter(calls: Int): Evaluator =
    val count = AtomicInteger()
    game =>
      if count.incrementAndGet > calls then Failure(IllegalStateException("network failed"))
      else filler.evaluate(game)

  /** The moves of the unfinished games in [[store]], by path. */
  private def unfinished(files: Map[String, Seq[Byte]]): Set[String] =
    files.keySet.filter(_.endsWith(".moves.jsonl"))

  @Test def testGameThatFailsFailsTheMatchAndKeepsOnlyItsMoves(): Unit =
    withModels()
    val before = snapshot(store)
    val error = Match.run(options(4, 1), store, failingAfter(20), filler, komi).failure.exception
    Assertions.assertEquals("network failed", error.getMessage)
    val after = snapshot(store)
    Assertions.assertTrue(unfinished(after).nonEmpty)
    Assertions.assertEquals(before, after -- unfinished(after))
    Assertions.assertTrue(Files.isDirectory(candidateDir))
    Assertions.assertFalse(Files.exists(Match.logPath(store, 5)))
    Assertions.assertFalse(Files.exists(store.resolve("5").resolve(Match.RejectedDirName)))

  @Test def testOpeningIsSampledSoThatSeedsDiffer(): Unit =
    val uniform = FakeEvaluator(Map(), 0.0)
    val start = Game.start(5, komi).success.value
    def game(seed: Long): Game = MatchGame.play(uniform, uniform, start, 4, seed).success.value
    Assertions.assertEquals(game(3).moves.toList, game(3).moves.toList)
    Assertions.assertNotEquals(game(3).moves.toList, game(4).moves.toList)

  @Test def testGameSeedsDifferFromSelfPlay(): Unit =
    val seeds = (0 until 100).map(Match.gameSeed(options(100, 55), _))
    Assertions.assertEquals(seeds.length, seeds.distinct.length)
    Assertions.assertFalse(seeds.contains(SelfPlayRecord.gameSeed(1, 5, 1, 0)))

  private def progressFile: Path = MatchProgress.path(store, options(4, 1))

  /** The game numbers and results of the progress file `file`, with the lines' match options. */
  private def progressLines(file: Path): List[(Int, Boolean, (Long, Int, Int))] =
    Files.readAllLines(file).asScala.toList.map(parse(_).value).map(line =>
      (
        field[Int](line, "game"),
        field[Boolean](line, "candidate_won"),
        (field[Long](line, "seed"), field[Int](line, "games"), field[Int](line, "simulations"))
      )
    )

  /** Records the games `numbers` of the match of `matchOptions` as won or lost by the candidate. */
  private def record(matchOptions: MatchOptions, won: Boolean, numbers: Int*): Unit =
    writeProgress(numbers.map(number =>
      MatchProgress.line(matchOptions, komi, number, GameResult(number % 2 == 0, won, None))
    ))

  private def writeProgress(lines: Seq[Json]): Unit =
    val _ = Files.writeString(progressFile, lines.map(line => s"${line.noSpaces}\n").mkString)

  /** The lines of the games 0 and 1, won, as before 0.8.8: without a komi and a margin. */
  private def recordWithoutKomi(matchOptions: MatchOptions): Unit =
    writeProgress(Seq(0, 1).map(number =>
      MatchProgress.line(matchOptions, komi, number, GameResult(number % 2 == 0, true, None))
        .mapObject(_.remove("komi").remove("margin"))
    ))

  @Test def testMarginsAreLoggedByTheCandidatesColour(): Unit =
    withModels()
    // the candidate wins as Black and loses as White, both to a Black that attacks a filler
    val outcome = Match.run(options(4, 1), store, blackAttacks, blackAttacks, komi).success.value
    val asBlack = field[List[Int]](onlyLine(store), "margins_as_black")
    val asWhite = field[List[Int]](onlyLine(store), "margins_as_white")
    Assertions.assertEquals((2, 2), (asBlack.length, asWhite.length))
    Assertions.assertTrue((asBlack ++ asWhite).forall(_ > komi))
    val games = outcome.result.games
    Assertions.assertEquals(asBlack, games.filter(_.candidateIsBlack).flatMap(_.margin))
    val moved = store.resolve(field[String](onlyLine(store), "moved_to"))
    val lines = Files.readAllLines(moved.resolve(MatchProgress.FileName)).asScala.toList
      .map(parse(_).value)
    Assertions.assertEquals(games.flatMap(_.margin), lines.map(field[Int](_, "margin")))
    Assertions.assertEquals(List(komi), lines.map(field[Double](_, "komi")).distinct)

  @Test def testMatchIsPlayedAtTheKomiOfItsOptions(): Unit =
    withFixtureModels(store)
    val (code, report, error) = executed(quick(store, 2, 0, "--komi=-3.5")*)
    Assertions.assertEquals(0, code, error)
    Assertions.assertEquals(-3.5, field[Double](onlyLine(store), "komi"))
    val made = "candidate 1 was made at komi 4.5, generation 0 at komi 4.5"
    Assertions.assertTrue(report.contains(s"komi -3.5; $made"), report)

  @Test def testResumeRefusesAnotherKomi(): Unit =
    withModels()
    val resumed = options(4, 1).copy(resume = true, komi = Some(-3.5))
    record(resumed, true, 0)
    val error = Match.run(resumed, store, filler, filler, -3.5).failure.exception
    Assertions.assertTrue(error.getMessage.contains("is of another match"), error.getMessage)
    Assertions.assertTrue(error.getMessage.contains("komi -3.5"), error.getMessage)

  @Test def testResumeReadsLinesWithoutKomiAndMargin(): Unit =
    withModels()
    val resumed = options(4, 1).copy(resume = true)
    recordWithoutKomi(resumed)
    val outcome = Match.run(resumed, store, filler, attacker, komi).success.value
    Assertions.assertEquals((2, 2), (outcome.recorded, outcome.result.wins))
    Seq("margins_as_black", "margins_as_white").foreach { margins =>
      Assertions.assertEquals(1, field[List[Int]](onlyLine(store), margins).length)
    }

  @Test def testResumeAtAKomiOfItsOwnRefusesLinesWithoutKomi(): Unit =
    withModels()
    val resumed = options(4, 1).copy(resume = true, komi = Some(-3.5))
    recordWithoutKomi(resumed)
    val error = Match.run(resumed, store, filler, attacker, -3.5).failure.exception
    Assertions.assertTrue(error.getMessage.contains("is of another match"), error.getMessage)

  private def counting(evaluator: Evaluator, calls: AtomicInteger): Evaluator = game =>
    calls.incrementAndGet
    evaluator.evaluate(game)

  @Test def testEachFinishedGameIsRecordedAndMovesWithTheCandidate(): Unit =
    withModels()
    Match.run(options(4, 0), store, filler, attacker, komi).success.value
    val moved = Match.rejectedDir(store, 5, 1, 1).resolve(MatchProgress.FileName)
    val lines = progressLines(moved)
    Assertions.assertEquals(List(0, 1, 2, 3), lines.map(_._1).sorted)
    Assertions.assertEquals(List(false), lines.map(_._2).distinct)
    Assertions.assertEquals(List((1L, 4, 1)), lines.map(_._3).distinct)

  @Test def testResumedMatchPlaysOnlyTheUnrecordedGamesAndDecidesOnAll(): Unit =
    withModels()
    // the candidate loses every game it plays: its two wins are those recorded
    val resumed = options(4, 1).copy(resume = true)
    record(resumed, true, 0, 1)
    val outcome = Match.run(resumed, store, filler, attacker, komi).success.value
    val result = outcome.result
    Assertions.assertEquals((2, 1, 1), (result.wins, result.winsAsBlack, result.winsAsWhite))
    Assertions.assertEquals((2, 2), (outcome.recorded, outcome.played))
    Assertions.assertTrue(outcome.promoted)
    val line = onlyLine(store)
    Assertions.assertEquals((4, 2), (field[Int](line, "games"), field[Int](line, "candidate_wins")))
    val moved = promotedDir.resolve(MatchProgress.FileName)
    Assertions.assertEquals(List(0, 1, 2, 3), progressLines(moved).map(_._1).sorted)
    val report = outcome.report(resumed, store, Device.Cpu, komi, komi, komi)
    Assertions.assertTrue(report.contains(": 2 games in "), report)
    Assertions.assertTrue(report.contains("2 more recorded by an earlier run"), report)

  private def decides(wins: Int, losses: Int, games: Int, threshold: Int): Boolean =
    val played = Seq.fill(wins)(true) ++ Seq.fill(losses)(false)
    MatchResult(played.map(GameResult(true, _, None))).decides(options(games, threshold))

  @Test def testMatchIsDecidedByMoreThan60PercentWinsOrHalfOfItsGamesLost(): Unit =
    Assertions.assertFalse(decides(120, 0, 200, 110))
    Assertions.assertTrue(decides(121, 0, 200, 110))
    Assertions.assertFalse(decides(0, 99, 200, 110))
    Assertions.assertTrue(decides(0, 100, 200, 110))

  @Test def testMatchIsNotDecidedWhileTheOtherResultIsPossible(): Unit =
    // a threshold above 60%: 130 wins are not enough yet
    Assertions.assertFalse(decides(130, 0, 200, 130))
    Assertions.assertTrue(decides(131, 0, 200, 130))
    // a threshold below half: with 100 games lost, the other 100 may still be won
    Assertions.assertFalse(decides(0, 100, 200, 60))
    Assertions.assertTrue(decides(0, 140, 200, 60))

  @Test def testWonMatchStopsOnceItIsDecided(): Unit =
    withModels()
    val outcome = Match.run(options(10, 5), store, attacker, filler, komi).success.value
    Assertions.assertTrue(outcome.promoted)
    Assertions.assertEquals((7, 7), (outcome.result.games.length, outcome.result.wins))
    val line = onlyLine(store)
    Assertions.assertEquals(
      (7, 10, 7),
      (
        field[Int](line, "games"),
        field[Int](line, "planned_games"),
        field[Int](line, "candidate_wins")
      )
    )
    val report = outcome.report(options(10, 5), store, Device.Cpu, komi, komi, komi)
    Assertions.assertTrue(report.contains("candidate won 7 of 7 games: 4 of 4 as Black"), report)
    Assertions.assertTrue(report.contains("decided after 7 of 10 games"), report)

  @Test def testLostMatchStopsOnceItIsDecided(): Unit =
    withModels()
    val outcome = Match.run(options(10, 5), store, filler, attacker, komi).success.value
    Assertions.assertFalse(outcome.promoted)
    Assertions.assertEquals((5, 0), (outcome.result.games.length, outcome.result.wins))

  @Test def testParallelMatchGivesUpTheGamesThatNoLongerCount(): Unit =
    withModels()
    val match40 = options(40, 22).copy(parallel = 8)
    val outcome = Match.run(match40, store, slow(attacker), slow(filler), komi).success.value
    Assertions.assertTrue(outcome.promoted)
    val games = outcome.result.games.length
    Assertions.assertTrue(games >= 25 && games < 40, games.toString)
    Assertions.assertEquals(
      games,
      progressLines(promotedDir.resolve(MatchProgress.FileName)).length
    )
    Assertions.assertTrue(unfinished(snapshot(store)).isEmpty)

  @Test def testResumedMatchThatIsDecidedPlaysNone(): Unit =
    withModels()
    val resumed = options(10, 5).copy(resume = true)
    record(resumed, true, 0, 1, 2, 3, 4, 5, 6)
    val saved = progressFile.resolveSibling("match-game-7.moves.jsonl")
    Files.writeString(saved, "{}\n")
    val calls = AtomicInteger()
    val outcome = Match.run(resumed, store, counting(filler, calls), filler, komi).success.value
    Assertions.assertEquals((0, 7, 0), (calls.get, outcome.recorded, outcome.played))
    Assertions.assertTrue(outcome.promoted)
    Assertions.assertTrue(unfinished(snapshot(store)).isEmpty)

  @Test def testResumedMatchIsTheMatchPlayedInOneRun(): Unit =
    val match8 = options(8, 0).copy(simulations = 4, resume = true)
    def lineOf(dir: Path, recorded: Seq[String]): Json =
      Files.createDirectories(OnnxModel.generationDir(dir, 5, 0))
      Files.createDirectories(OnnxModel.candidateDir(dir, 5, 1))
      Files.writeString(MatchProgress.path(dir, match8), recorded.map(_ + "\n").mkString)
      val centre = FakeEvaluator(Map(62 -> 2f), 0.0)
      Match.run(match8, dir, centre, FakeEvaluator(Map(), 0.0), komi).success.value
      onlyLine(dir).mapObject(_.remove("duration_seconds").remove("finished"))
    val whole = store.resolve("whole")
    val line = lineOf(whole, Seq())
    val moved = whole.resolve(field[String](line, "moved_to")).resolve(MatchProgress.FileName)
    val lines = Files.readAllLines(moved).asScala.toSeq
    Assertions.assertEquals(line, lineOf(store.resolve("resumed"), lines.take(5)))

  @Test def testResumedMatchGoesOnInTheMiddleOfAGame(): Unit =
    // with one simulation these players draw nothing: the match is that of one run
    def decided(): Json = onlyLine(store).mapObject(_.remove("duration_seconds").remove("finished"))
    withModels()
    val wholeCalls = AtomicInteger()
    Match.run(options(4, 1), store, counting(filler, wholeCalls), attacker, komi).success.value
    val whole = decided()
    deleteStore()
    withModels()
    Match.run(options(4, 1), store, failingAfter(60), attacker, komi).failure
    val calls = AtomicInteger()
    val resumed = options(4, 1).copy(resume = true)
    Match.run(resumed, store, counting(filler, calls), attacker, komi).success.value
    Assertions.assertEquals(whole, decided())
    Assertions.assertTrue(calls.get < wholeCalls.get - 50, s"$calls of $wholeCalls")
    Assertions.assertTrue(unfinished(snapshot(store)).isEmpty)

  @Test def testUnfinishedGameWithoutResumeFailsBeforeItPlays(): Unit =
    withModels()
    Match.run(options(4, 1), store, failingAfter(20), filler, komi).failure
    val calls = AtomicInteger()
    val before = snapshot(store)
    val error =
      Match.run(options(4, 1), store, counting(filler, calls), filler, komi).failure.exception
    Assertions.assertTrue(error.getMessage.contains("--resume"), error.getMessage)
    Assertions.assertEquals(0, calls.get)
    Assertions.assertEquals(before, snapshot(store))

  @Test def testPartialLastLineIsCutOffAndItsGamePlayedAgain(): Unit =
    withModels()
    val resumed = options(4, 1).copy(resume = true)
    record(resumed, true, 0)
    val won = GameResult(false, true, None)
    val partial = MatchProgress.line(resumed, komi, 1, won).noSpaces.take(20)
    Files.writeString(progressFile, partial, StandardOpenOption.APPEND)
    val outcome = Match.run(resumed, store, filler, attacker, komi).success.value
    Assertions.assertEquals((1, 3), (outcome.recorded, outcome.played))
    Assertions.assertEquals(1, outcome.result.wins)
    val moved = Match.rejectedDir(store, 5, 1, 1).resolve(MatchProgress.FileName)
    Assertions.assertEquals(List(0, 1, 2, 3), progressLines(moved).map(_._1).sorted)

  @Test def testProgressOfAnotherMatchFailsBeforeItPlays(): Unit =
    val resumed = options(4, 1).copy(resume = true)
    val others = Seq(resumed.copy(seed = 2), resumed.copy(games = 6), resumed.copy(simulations = 2))
    others.foreach { other =>
      withModels()
      record(other, true, 0)
      val calls = AtomicInteger()
      val before = snapshot(store)
      val error =
        Match.run(resumed, store, counting(filler, calls), filler, komi).failure.exception
      Assertions.assertTrue(error.getMessage.contains(progressFile.toString), error.getMessage)
      Assertions.assertTrue(error.getMessage.contains("another match"), error.getMessage)
      Assertions.assertEquals(0, calls.get)
      Assertions.assertEquals(before, snapshot(store))
    }

  /** Runs a resumed match on a progress file of `text`, which must fail naming the file with
    * `message`, without a network call or a change to the store.
    */
  private def failsBeforeItPlays(text: String, message: String): Unit =
    withModels()
    Files.writeString(progressFile, text)
    val calls = AtomicInteger()
    val before = snapshot(store)
    val resumed = options(4, 1).copy(resume = true)
    val error = Match.run(resumed, store, counting(filler, calls), filler, komi).failure.exception
    Assertions.assertTrue(error.getMessage.contains(progressFile.toString), error.getMessage)
    Assertions.assertTrue(error.getMessage.contains(message), error.getMessage)
    Assertions.assertEquals(0, calls.get)
    Assertions.assertEquals(before, snapshot(store))

  @Test def testProgressOfAGameOutsideTheMatchFailsBeforeItPlays(): Unit =
    val resumed = options(4, 1).copy(resume = true)
    Seq(4, -1).foreach { number =>
      val line = MatchProgress.line(resumed, komi, number, GameResult(true, true, None)).noSpaces
      failsBeforeItPlays(s"$line\n", s"records game $number of 4")
    }

  @Test def testProgressLineThatIsNotAGameFailsBeforeItPlays(): Unit =
    failsBeforeItPlays("{\"game\": 0}\n", "is not a game of a match")

  @Test def testParallelGamesEachRecordOneWholeLine(): Unit =
    withModels()
    val parallel = options(8, 0).copy(simulations = 4, parallel = 8)
    val centre = FakeEvaluator(Map(62 -> 2f), 0.0)
    Match.run(parallel, store, slow(FakeEvaluator(Map(), 0.0)), slow(centre), komi).success.value
    val moved = store.resolve(field[String](onlyLine(store), "moved_to"))
      .resolve(MatchProgress.FileName)
    Assertions.assertEquals((0 until 8).toList, progressLines(moved).map(_._1).sorted)

  @Test def testProgressFileWithoutResumeFailsBeforeItPlays(): Unit =
    withModels()
    record(options(4, 1), true, 0)
    val calls = AtomicInteger()
    val before = snapshot(store)
    val error =
      Match.run(options(4, 1), store, counting(filler, calls), filler, komi).failure.exception
    Assertions.assertTrue(error.getMessage.contains(progressFile.toString), error.getMessage)
    Assertions.assertTrue(error.getMessage.contains("--resume"), error.getMessage)
    Assertions.assertEquals(0, calls.get)
    Assertions.assertEquals(before, snapshot(store))

  @Test def testResumedMatchWithEveryGameRecordedPlaysNone(): Unit =
    withModels()
    val resumed = options(4, 1).copy(resume = true)
    record(resumed, false, 0, 1, 2, 3)
    val calls = AtomicInteger()
    val outcome = Match.run(resumed, store, counting(filler, calls), filler, komi).success.value
    Assertions.assertEquals(0, calls.get)
    Assertions.assertEquals((4, 0, 0), (outcome.recorded, outcome.played, outcome.result.wins))
    Assertions.assertTrue(Files.isDirectory(Match.rejectedDir(store, 5, 1, 1)))

  @Test def testProgressOfAnotherMatchExitsWithoutPlaying(): Unit =
    withFixtureModels(store)
    record(options(2, 1), true, 0)
    val (code, _, error) =
      executed(quick(store, 4, 1, "--resume")*)
    Assertions.assertEquals(Cli.FailureExitCode, code)
    Assertions.assertTrue(error.contains(progressFile.toString), error)
    Assertions.assertEquals(List(), logLines(store))

  @Test def testFixtureModelsPlayAMatchAndReportIt(): Unit =
    withFixtureModels(store)
    val (code, report, error) =
      executed(quick(store, 2, 0)*)
    Assertions.assertEquals(0, code, error)
    val line = onlyLine(store)
    val promoted = field[Boolean](line, "promoted")
    Assertions.assertEquals(promoted, Files.isDirectory(promotedDir))
    Assertions.assertEquals(!promoted, Files.isDirectory(Match.rejectedDir(store, 5, 1, 1)))
    Assertions.assertFalse(Files.exists(candidateDir))
    // threshold 0 of 2 games: promoted with one win
    Assertions.assertEquals(promoted, field[Int](line, "candidate_wins") >= 1)
    Assertions.assertTrue(report.contains(" of 1 as Black, "), report)
    // the line that the training dashboard shows as the match result
    val wins = field[Int](line, "candidate_wins")
    val result = s"candidate won $wins of 2 games: "
    Assertions.assertTrue(report.linesIterator.exists(_.startsWith(result)), report)
    val batching = "games per hour, positions per network call: "
    Assertions.assertTrue(report.contains(batching), report)
    Assertions.assertTrue(report.contains(Match.logPath(store, 5).toString), report)

  @Test def testSameSeedGivesTheSameMatchOnTheCpu(): Unit =
    val stores = Seq("first", "second").map(store.resolve)
    stores.foreach(withFixtureModels)
    val results = stores.map { dir =>
      val (code, _, error) =
        executed(quick(dir, 4, 1, "--parallel", "1")*)
      Assertions.assertEquals(0, code, error)
      val line = onlyLine(dir)
      line.mapObject(_.remove("duration_seconds").remove("finished"))
    }
    Assertions.assertEquals(results.head, results.last)

  @Test def testMissingCandidateModelExitsWithoutPlaying(): Unit =
    Files.createDirectories(OnnxModel.generationDir(store, 5, 0))
    val (code, _, error) = executed(args(store)*)
    Assertions.assertEquals(Cli.FailureExitCode, code)
    Assertions.assertTrue(error.contains(OnnxModel.candidatePath(store, 5, 1).toString), error)
    Assertions.assertEquals(List(), logLines(store))

  @Test def testMissingOpponentExitsWithoutPlaying(): Unit =
    withFixtureModels(store)
    Files.delete(OnnxModel.path(store, 5, 0))
    val before = snapshot(store)
    val (code, _, error) = executed(args(store)*)
    Assertions.assertEquals(Cli.FailureExitCode, code)
    Assertions.assertTrue(error.contains(OnnxModel.path(store, 5, 0).toString), error)
    Assertions.assertEquals(before, snapshot(store))

  @Test def testPromotedGenerationExitsWithoutPlaying(): Unit =
    withFixtureModels(store)
    Files.createDirectories(promotedDir)
    val before = snapshot(store)
    val (code, _, error) = executed(args(store)*)
    Assertions.assertEquals(Cli.FailureExitCode, code)
    Assertions.assertTrue(error.contains(promotedDir.toString), error)
    Assertions.assertEquals(before, snapshot(store))

  @Test def testBadOptionExitsWithTheUsage(): Unit =
    val (code, _, error) = executed(args(store, "--games", "3")*)
    Assertions.assertEquals(Cli.BadOptionsExitCode, code)
    Assertions.assertTrue(error.contains("Usage"), error)

  @Test def testHelpPrintsTheUsage(): Unit =
    val (code, usage, error) = executed("--help")
    Assertions.assertEquals(0, code)
    Assertions.assertTrue(usage.contains(MatchOptions.Usage), usage)
    Assertions.assertEquals("", error)
