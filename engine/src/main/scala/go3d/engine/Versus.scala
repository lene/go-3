package go3d.engine

import cats.syntax.all.*
import go3d.Game
import go3d.client.SetStrategy
import io.circe.Json

import java.nio.file.{Path, Paths}
import java.time.Instant
import scala.util.{Failure, Success, Try, Using}

/** A test match: a promoted generation, or a rejected candidate, plays `SetStrategy` bots or
  * another promoted generation, to measure it; nothing is promoted or moved
  * (`docs/model-contract.md`, The test log).
  *
  * {{{
  * sbt "engine/runMain go3d.engine.Versus --size 5 --generation 2 --opponent closestToCenter"
  * }}}
  *
  * The colours alternate, so each side is Black in half the games, and every game starts at the
  * komi of the generation that plays, with area scoring. The result is appended as a line to the
  * test log `<store>/<size>/tests.jsonl` once every game is played; a match that is stopped or
  * fails logs nothing. Options that are not valid exit with [[Cli.BadOptionsExitCode]]; a
  * generation that is not in the store, a model that does not load, a strategy that `SetStrategy`
  * does not know or a game that fails exit with [[Cli.FailureExitCode]].
  */
object Versus:
  val LogFileName: String = "tests.jsonl"

  /** How the games of the test log line were played: by this engine, without a server. */
  val PlayedByEngine: String = "engine"

  def main(args: Array[String]): Unit = Cli.exit(execute(args.toIndexedSeq))

  /** Runs the test match with the options in `args` and returns the exit code. */
  def execute(args: Seq[String]): Int =
    Cli.execute(VersusOptions.Usage, VersusOptions.asksForHelp(args), VersusOptions.parse(args))(
      playWithModels
    )

  /** The test log of size `size`: one JSON object per line, one line per test match. */
  def logPath(store: Path, size: Int): Path = JsonLines.path(store, size, LogFileName)

  /** The seed of game `number` of a test match with `options`: other than any seed of self-play
    * and of a promotion match.
    */
  def gameSeed(options: VersusOptions, number: Int): Long =
    val attempt = options.attempt.fold("")(number => s"-$number")
    val players = s"${options.size}/${options.generation}$attempt/${options.opponent.argument}"
    Parallel.seed(s"versus/${options.seed}/$players/$number")

  /** Plays the test match of `options` with the models of the store and returns the report. */
  private def playWithModels(options: VersusOptions): Try[String] =
    def load(path: Path) = OnnxModel.load(path, options.size, options.device)
    for
      store <- Try(Paths.get(options.modelStore))
      player <- load(playerPath(options, store))
      report <- Using(player) { player =>
        withRival(options.opponent, other => load(OnnxModel.path(store, options.size, other)))(
          run(options, store, player, _, player.komi)
        ).map(_.report(options, store, player.device, player.komi))
      }.flatten
    yield report

  /** The model that plays: the promoted generation's or the rejected candidate's. */
  private def playerPath(options: VersusOptions, store: Path): Path =
    options.attempt.fold(OnnxModel.path(store, options.size, options.generation)) { attempt =>
      Match.rejectedDir(store, options.size, options.generation, attempt)
        .resolve(OnnxModel.FileName)
    }

  /** `play` against the rival of `opponent`: the model of its generation, closed after the
    * games, or its bot.
    */
  private def withRival[A](opponent: Opponent, load: Int => Try[OnnxModel])(
      play: Rival => Try[A]
  ): Try[A] = opponent match
    case Opponent.Generation(generation) =>
      load(generation).flatMap(model => Using(model)(model => play(Rival.Model(model))).flatten)
    case Opponent.Strategies(names) => play(Rival.Bot(names))

  /** Plays the test match of `options` in the model store `store`: `player` against `rival` at
    * `komi`, `parallel` games at a time with one [[BatchingEvaluator]] per model, and appends its
    * line to the test log. Unknown strategies fail before a game is played.
    */
  def run(
      options: VersusOptions,
      store: Path,
      player: Evaluator,
      rival: Rival,
      komi: Double
  ): Try[VersusOutcome] =
    val started = System.nanoTime
    for
      start <- Game.start(options.size, komi)
      _ <- knownStrategies(rival)
      (games, batches) <- playGames(options, player, rival, start)
      outcome = VersusOutcome(MatchResult(games), System.nanoTime - started, batches)
      line = outcome.logLine(options, komi, Instant.now)
      _ <- JsonLines.append(logPath(store, options.size), line)
    yield outcome

  /** A failure if `SetStrategy` does not know a strategy of the bot. */
  private def knownStrategies(rival: Rival): Try[Unit] = rival match
    case Rival.Bot(names) =>
      names.filterNot(SetStrategy.Names.contains) match
        case Seq() => Success(())
        case unknown =>
          Failure(IllegalArgumentException(s"unknown strategies: ${unknown.mkString(", ")}"))
    case Rival.Model(_) => Success(())

  private def playGames(
      options: VersusOptions,
      player: Evaluator,
      rival: Rival,
      start: Game
  ): Try[(Seq[GameResult], MeanBatches)] =
    Using.Manager { use =>
      val players = use(BatchingEvaluator(player, options.parallel))
      def against(opponent: => Player) =
        playAll(options, start, SearchPlayer(players, options.simulations), opponent)
      rival match
        case Rival.Bot(names) =>
          against(StrategyPlayer(names)).map(_ -> MeanBatches(players.meanBatch, 0.0))
        case Rival.Model(model) =>
          val opponents = use(BatchingEvaluator(model, options.parallel))
          against(SearchPlayer(opponents, options.simulations)).map(
            _ -> MeanBatches(players.meanBatch, opponents.meanBatch)
          )
    }.flatten

  /** Every game of `options` from `start`, in their order, `parallel` at a time. A search of its
    * own per game: a search keeps no state between moves, but a game must not wait for another
    * one's.
    */
  private def playAll(
      options: VersusOptions,
      start: Game,
      player: => Player,
      opponent: => Player
  ): Try[Seq[GameResult]] =
    Parallel.games(0 until options.games, options.parallel) { number =>
      MatchGame.playAlternating(number, player, opponent, start, gameSeed(options, number))
    }.sequence

/** The opponent of a test match as it plays: the model of a generation, or a bot. */
enum Rival:
  case Model(evaluator: Evaluator)
  case Bot(strategies: Seq[String])

/** A test match that was played: the player's wins (the "candidate" of [[MatchResult]] is the
  * generation that plays), the wall-clock time, and the batches its models evaluated; the
  * opponent's batch is 0 for a bot.
  */
final case class VersusOutcome(result: MatchResult, nanos: Long, batches: MeanBatches):
  private def seconds: Double = nanos / 1e9

  /** The line of the test log (`docs/model-contract.md`, The test log), finished at `finished`. */
  def logLine(options: VersusOptions, komi: Double, finished: Instant): Json =
    val opponent = options.opponent match
      case Opponent.Generation(generation) => Json.obj("generation" -> Json.fromInt(generation))
      case Opponent.Strategies(names) =>
        Json.obj("strategy" -> Json.fromString(names.mkString(",")))
    val player = Seq("player" -> Json.fromInt(options.generation)) ++
      options.attempt.map(number => "attempt" -> Json.fromInt(number))
    val rest = Seq(
      "opponent" -> opponent,
      "games" -> Json.fromInt(options.games),
      "simulations" -> Json.fromInt(options.simulations),
      "seed" -> Json.fromLong(options.seed),
      "komi" -> Json.fromDoubleOrNull(komi),
      "wins" -> Json.fromInt(result.wins),
      "wins_as_black" -> Json.fromInt(result.winsAsBlack),
      "wins_as_white" -> Json.fromInt(result.winsAsWhite),
      "played" -> Json.fromString(Versus.PlayedByEngine),
      "game_ids" -> Json.arr(),
      "duration_seconds" -> Json.fromDoubleOrNull(seconds),
      "finished" -> Json.fromString(finished.toString)
    )
    Json.fromFields(("size" -> Json.fromInt(options.size)) +: (player ++ rest))

  def report(options: VersusOptions, store: Path, device: Device, komi: Double): String =
    val half = options.games / 2
    val opponent = options.opponent match
      case Opponent.Generation(generation) => s"generation $generation"
      case Opponent.Strategies(names) => s"the bot ${names.mkString(",")}"
    val run = s"${options.player} against $opponent of size ${options.size}"
    val time = SelfPlaySummary.oneDecimal(seconds)
    val games = s"${options.simulations} simulations: ${options.games} games in $time s"
    val perHour = SelfPlaySummary.oneDecimal(SelfPlaySummary.perHour(options.games, nanos))
    val batch = SelfPlaySummary.oneDecimal(batches.candidate)
    val opponentBatch = options.opponent match
      case Opponent.Generation(_) => s", ${SelfPlaySummary.oneDecimal(batches.opponent)} opponent"
      case Opponent.Strategies(_) => ""
    val black = s"${result.winsAsBlack} of $half as Black"
    val white = s"${result.winsAsWhite} of $half as White"
    Seq(
      s"$run on ${device.name}, $games",
      s"$perHour games per hour, positions per network call: $batch player$opponentBatch",
      s"komi $komi, the player's, area scoring",
      s"player won ${result.wins} of ${options.games} games: $black, $white",
      s"test log: ${Versus.logPath(store, options.size)}"
    ).mkString("\n")
