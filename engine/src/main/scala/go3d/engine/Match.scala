package go3d.engine

import cats.syntax.all.*
import go3d.{Game, Move, Pass}
import io.circe.Json

import java.nio.file.{Files, Path, Paths, StandardCopyOption}
import java.time.Instant
import java.util.concurrent.atomic.AtomicReference
import scala.jdk.CollectionConverters.*
import scala.util.control.NoStackTrace
import scala.util.{Failure, Success, Try, Using}

/** The promotion match: the candidate for generation `g` plays the promoted generation `g - 1`,
  * and is promoted if it wins more than the threshold (`docs/model-contract.md`, Storage).
  *
  * {{{
  * sbt "engine/runMain go3d.engine.Match --size 5 --generation 1"
  * }}}
  *
  * The colours alternate, so each side is Black in half the games. Every game starts at the komi
  * `--komi`, or without it at that of the candidate, which training refits from self-play. The
  * loop fits `--komi` to the margins of the last match, since games without the noise of
  * self-play can favour a colour at the candidate's komi. The match stops once it is decided
  * ([[MatchResult.decides]]): the games being played then are given up, and the result is that of
  * the games that finished. Each game that finishes is recorded in the
  * candidate's [[MatchProgress]] file, which `--resume` reads to play only the other games. The
  * result is appended as a line to the match log `<store>/<size>/matches.jsonl`;
  * then the candidate's directory `candidates/<g>/` is renamed to `<g>/` if it won, else to
  * `rejected/<g>-<attempt>/`. Options that are not valid exit with [[Cli.BadOptionsExitCode]]; a
  * promoted generation `g`, a missing candidate or generation `g - 1`, a model that does not load,
  * a progress file without `--resume` or of another match, or a game that fails exit with
  * [[Cli.FailureExitCode]] and log and rename nothing, keeping the games that finished in the
  * progress file and the moves of the others, from which `--resume` goes on ([[UnfinishedGame]]).
  */
object Match:
  val RejectedDirName: String = "rejected"
  val LogFileName: String = "matches.jsonl"

  def main(args: Array[String]): Unit = Cli.exit(execute(args.toIndexedSeq))

  /** Runs the match with the options in `args` and returns the exit code. */
  def execute(args: Seq[String]): Int =
    Cli.execute(MatchOptions.Usage, MatchOptions.asksForHelp(args), MatchOptions.parse(args))(
      playWithModels
    )

  /** The directory that attempt `attempt` of the candidate for `generation` is set aside to. */
  def rejectedDir(store: Path, size: Int, generation: Int, attempt: Int): Path =
    store.resolve(size.toString).resolve(RejectedDirName).resolve(s"$generation-$attempt")

  /** The match log of size `size`: one JSON object per line, one line per match. */
  def logPath(store: Path, size: Int): Path = JsonLines.path(store, size, LogFileName)

  /** Plays the match of `options` with the models of the store and returns the report. */
  private def playWithModels(options: MatchOptions): Try[String] =
    def load(path: Path) = OnnxModel.load(path, options.size, options.device)
    for
      store <- Try(Paths.get(options.modelStore))
      _ <- notPromoted(store, options)
      candidate <- load(OnnxModel.candidatePath(store, options.size, options.generation))
      report <- Using(candidate) { candidate =>
        load(OnnxModel.path(store, options.size, options.opponent)).flatMap { opponent =>
          Using(opponent) { opponent =>
            val komi = options.komi.getOrElse(candidate.komi)
            run(options, store, candidate, opponent, komi).map(
              _.report(options, store, candidate.device, komi, candidate.komi, opponent.komi)
            )
          }.flatten
        }
      }.flatten
    yield report

  /** Plays the match of `options` in the model store `store` with `candidate` and `opponent` at
    * `komi`, `parallel` games at a time, sharing one [[BatchingEvaluator]] per model, appends its
    * line to the match log, and promotes or sets aside the candidate's directory. The candidate's
    * directory must exist, the generation must not be promoted yet, and its [[MatchProgress]] file
    * must be absent, or with `resume` of this match: otherwise nothing is played, logged or
    * renamed. With `resume`, only the games that the file does not record are played, and the
    * result counts every game that finished.
    */
  def run(
      options: MatchOptions,
      store: Path,
      candidate: Evaluator,
      opponent: Evaluator,
      komi: Double
  ): Try[MatchOutcome] =
    val started = System.nanoTime
    val source = OnnxModel.candidateDir(store, options.size, options.generation)
    for
      _ <- notPromoted(store, options)
      _ <- if Files.isDirectory(source) then Success(()) else Failure(missing(source))
      (progress, recorded) <- MatchProgress.open(store, options, komi)
      start <- Game.start(options.size, komi)
      tally = Tally(options, recorded.values.toSeq)
      left = (0 until options.games).filterNot(recorded.contains).toVector
      numbers = if tally.decided then Seq() else left
      (played, batches) <- playGames(options, candidate, opponent, start, numbers, progress, tally)
      _ <- left.traverse(number => Try(Files.deleteIfExists(progress.gamePath(number))))
      attempt <- nextAttempt(store, options)
      games = (recorded ++ played).toSeq.sortBy(_._1).map(_._2)
      result = MatchResult(games)
      promoted = result.wins > options.threshold
      target =
        if promoted then OnnxModel.generationDir(store, options.size, options.generation)
        else rejectedDir(store, options.size, options.generation, attempt)
      nanos = System.nanoTime - started
      outcome = MatchOutcome(result, recorded.size, promoted, attempt, target, nanos, batches)
      _ <- if Files.exists(target) then Failure(exists(target)) else Success(())
      _ <- appendToLog(store, options, komi, outcome)
      _ <- Try(Files.createDirectories(target.getParent))
      _ <- Try(Files.move(source, target, StandardCopyOption.ATOMIC_MOVE))
    yield outcome

  /** The seed of game `number` of a match with `options`: other than any seed of self-play. */
  def gameSeed(options: MatchOptions, number: Int): Long =
    Parallel.seed(s"match/${options.seed}/${options.size}/${options.generation}/$number")

  /** The results by number of the games `numbers` of `options` from `start`, `parallel` at a
    * time, with each model behind a [[BatchingEvaluator]] of its own, and the positions per
    * network call of each. Each game is recorded in `progress` and `tally` when it finishes, and
    * its moves are saved until then ([[UnfinishedGame]]). Once `tally` is decided, no game
    * starts, and those being played end at their next move without a result.
    */
  private def playGames(
      options: MatchOptions,
      candidate: Evaluator,
      opponent: Evaluator,
      start: Game,
      numbers: Seq[Int],
      progress: MatchProgress,
      tally: Tally
  ): Try[(Seq[(Int, GameResult)], MeanBatches)] =
    UnfinishedGame.announce(numbers.map(progress.gamePath))
    Using.Manager { use =>
      val candidates = use(BatchingEvaluator(candidate, options.parallel))
      val opponents = use(BatchingEvaluator(opponent, options.parallel))
      def play(number: Int): Try[(Int, GameResult)] =
        val path = progress.gamePath(number)
        val seed = gameSeed(options, number)
        val candidate = SearchPlayer(candidates, options.simulations)
        val opponent = SearchPlayer(opponents, options.simulations)
        for
          saved <- UnfinishedGame.open(path, start, options.simulations, seed)
          save = (move: Move | Pass) => tally.goesOn.flatMap(_ => saved.save(move, Vector()))
          result <- MatchGame
            .playAlternating(number, candidate, opponent, saved.game, saved.seed, save)
          _ <- progress.append(number, result)
          _ <- saved.delete()
          _ = tally.add(result)
        yield number -> result
      val games = Parallel.gamesThatCount(numbers, options.parallel) { number =>
        tally.goesOn.flatMap(_ => play(number)) match
          case Failure(Decided) => None
          case played => Some(played)
      }
      val batches = MeanBatches(candidates.meanBatch, opponents.meanBatch)
      games.flatten.sequence.map(_ -> batches)
    }.flatten

  /** Ends a game of a match that is decided. */
  private object Decided extends IllegalStateException("the match is decided") with NoStackTrace

  /** The games of the match of `options` that have finished, from all its threads. */
  final private class Tally(options: MatchOptions, recorded: Seq[GameResult]):
    private val result = AtomicReference(MatchResult(recorded))

    def add(game: GameResult): Unit =
      val _ = result.updateAndGet(before => MatchResult(before.games :+ game))

    def decided: Boolean = result.get.decides(options)

    /** Fails with [[Decided]] once the match is decided. */
    def goesOn: Try[Unit] = if decided then Failure(Decided) else Success(())

  private def notPromoted(store: Path, options: MatchOptions): Try[Unit] =
    val promoted = OnnxModel.generationDir(store, options.size, options.generation)
    if Files.exists(promoted) then
      Failure(
        IllegalStateException(s"$promoted exists: generation ${options.generation} is promoted")
      )
    else Success(())

  private def missing(path: Path) = IllegalStateException(s"no candidate at $path")

  private def exists(path: Path) = IllegalStateException(s"$path exists and is not overwritten")

  /** The next attempt of the candidate of `options`: one more than the highest attempt set aside,
    * 1 if none was.
    */
  private def nextAttempt(store: Path, options: MatchOptions): Try[Int] =
    val rejected = store.resolve(options.size.toString).resolve(RejectedDirName)
    val pattern = s"${options.generation}-([0-9]+)".r
    if !Files.isDirectory(rejected) then Success(1)
    else
      Using(Files.list(rejected)) { entries =>
        entries.iterator.asScala.map(_.getFileName.toString).collect {
          case pattern(attempt) => attempt.toInt
        }.maxOption.fold(1)(_ + 1)
      }

  private def appendToLog(
      store: Path,
      options: MatchOptions,
      komi: Double,
      outcome: MatchOutcome
  ): Try[Unit] =
    JsonLines.append(
      logPath(store, options.size),
      outcome.logLine(options, store, komi, Instant.now)
    )

/** A game of a match: whether the candidate was Black, whether it won, and Black's score minus
  * White's without the komi, None for a game recorded before 0.8.8.
  */
final case class GameResult(
    candidateIsBlack: Boolean,
    candidateWon: Boolean,
    margin: Option[Int]
)

/** The candidate's wins in the games of a match. */
final case class MatchResult(games: Seq[GameResult]):
  def winsAsBlack: Int = games.count(game => game.candidateIsBlack && game.candidateWon)

  def winsAsWhite: Int = games.count(game => !game.candidateIsBlack && game.candidateWon)

  def wins: Int = winsAsBlack + winsAsWhite

  /** The margins of the games in which the candidate was Black, or of those as White. */
  def margins(asBlack: Boolean): Seq[Int] =
    games.filter(_.candidateIsBlack == asBlack).flatMap(_.margin)

  /** Whether these games of the match of `options` settle it, so that the others need not be
    * played: the candidate won more than 60% of the match's games or lost at least half of them,
    * and the other games cannot change whether it is promoted.
    */
  def decides(options: MatchOptions): Boolean =
    val losses = games.length - wins
    val won = wins * 10 > options.games * 6 && wins > options.threshold
    val lost = losses * 2 >= options.games && options.games - losses <= options.threshold
    won || lost

/** The positions per network call on average of the candidate and of its opponent. */
final case class MeanBatches(candidate: Double, opponent: Double)

/** A match that was played: its result, the games of it that an earlier run recorded, whether the
  * candidate was promoted, the attempt it was for that generation, the directory the candidate
  * went to, the wall-clock time of this run, and the batches its models evaluated.
  */
final case class MatchOutcome(
    result: MatchResult,
    recorded: Int,
    promoted: Boolean,
    attempt: Int,
    target: Path,
    nanos: Long,
    batches: MeanBatches
):
  private def seconds: Double = nanos / 1e9

  /** The games that this run played, without those recorded before. */
  def played: Int = result.games.length - recorded

  /** The line of the match log (`docs/model-contract.md`, Storage), finished at `finished`. */
  def logLine(options: MatchOptions, store: Path, komi: Double, finished: Instant): Json =
    Json.obj(
      "size" -> Json.fromInt(options.size),
      "generation" -> Json.fromInt(options.generation),
      "opponent" -> Json.fromInt(options.opponent),
      "attempt" -> Json.fromInt(attempt),
      "games" -> Json.fromInt(result.games.length),
      "planned_games" -> Json.fromInt(options.games),
      "simulations" -> Json.fromInt(options.simulations),
      "threshold" -> Json.fromInt(options.threshold),
      "seed" -> Json.fromLong(options.seed),
      "komi" -> Json.fromDoubleOrNull(komi),
      "margins_as_black" -> Json.fromValues(result.margins(asBlack = true).map(Json.fromInt)),
      "margins_as_white" -> Json.fromValues(result.margins(asBlack = false).map(Json.fromInt)),
      "candidate_wins" -> Json.fromInt(result.wins),
      "candidate_wins_as_black" -> Json.fromInt(result.winsAsBlack),
      "candidate_wins_as_white" -> Json.fromInt(result.winsAsWhite),
      "promoted" -> Json.fromBoolean(promoted),
      "moved_to" -> Json.fromString(store.relativize(target).toString),
      "duration_seconds" -> Json.fromDoubleOrNull(seconds),
      "finished" -> Json.fromString(finished.toString)
    )

  def report(
      options: MatchOptions,
      store: Path,
      device: Device,
      komi: Double,
      candidateKomi: Double,
      opponentKomi: Double
  ): String =
    val opponent = options.opponent
    val games = result.games.length
    val asBlack = result.games.count(_.candidateIsBlack)
    val time = SelfPlaySummary.oneDecimal(seconds)
    val run =
      s"candidate ${options.generation} against generation $opponent of size ${options.size}"
    val earlier = if recorded > 0 then s", $recorded more recorded by an earlier run" else ""
    val pace = s"${options.simulations} simulations: $played games in $time s$earlier"
    val perHour = SelfPlaySummary.oneDecimal(SelfPlaySummary.perHour(played, nanos))
    val candidateBatch = SelfPlaySummary.oneDecimal(batches.candidate)
    val opponentBatch = SelfPlaySummary.oneDecimal(batches.opponent)
    val batching = s"positions per network call: $candidateBatch candidate, $opponentBatch opponent"
    val black = s"${result.winsAsBlack} of $asBlack as Black"
    val white = s"${result.winsAsWhite} of ${games - asBlack} as White"
    val stopped =
      if games < options.games then Seq(s"decided after $games of ${options.games} games")
      else Seq()
    val decision =
      if promoted then s"promoted with more than ${options.threshold} wins: $target"
      else s"rejected with ${options.threshold} wins or fewer: set aside to $target"
    val candidateMade = s"candidate ${options.generation} was made at komi $candidateKomi"
    val lines = Seq(
      s"$run on ${device.name}, $pace",
      s"$perHour games per hour, $batching",
      s"komi $komi; $candidateMade, generation $opponent at komi $opponentKomi",
      s"candidate won ${result.wins} of $games games: $black, $white"
    )
    (lines ++ stopped ++ Seq(decision, s"match log: ${Match.logPath(store, options.size)}"))
      .mkString("\n")
