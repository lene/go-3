package go3d.engine

import cats.syntax.all.*
import go3d.{Black, Game, White}
import io.circe.Json

import java.nio.charset.StandardCharsets
import java.nio.file.{Files, Path, Paths, StandardOpenOption}
import java.time.Instant
import scala.util.{Failure, Success, Try, Using}

/** A test match: a promoted generation plays `SetStrategy` bots or another promoted generation,
  * to measure it; nothing is promoted or moved (`docs/model-contract.md`, The test log).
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
  def logPath(store: Path, size: Int): Path = store.resolve(size.toString).resolve(LogFileName)

  /** The seed of game `number` of a test match with `options`: other than any seed of self-play
    * and of a promotion match.
    */
  def gameSeed(options: VersusOptions, number: Int): Long =
    val players = s"${options.size}/${options.generation}/${options.opponent.argument}"
    Parallel.seed(s"versus/${options.seed}/$players/$number")

  /** Plays the test match of `options` with the models of the store and returns the report. */
  private def playWithModels(options: VersusOptions): Try[String] =
    def load(store: Path, generation: Int) =
      OnnxModel.load(OnnxModel.path(store, options.size, generation), options.size, options.device)
    for
      store <- Try(Paths.get(options.modelStore))
      player <- load(store, options.generation)
      report <- Using(player) { player =>
        val outcome = options.opponent match
          case Opponent.Generation(generation) =>
            load(store, generation).flatMap(opponent =>
              Using(opponent)(model =>
                run(options, store, player, Some(model), player.komi)
              ).flatten
            )
          case Opponent.Strategies(_) => run(options, store, player, None, player.komi)
        outcome.map(_.report(options, store, player.device, player.komi))
      }.flatten
    yield report

  /** Plays the test match of `options` in the model store `store`: `player` against
    * `opponentModel`, which is there if and only if the opponent is a generation, else against
    * the bot of the strategies, at `komi`, `parallel` games at a time with one
    * [[BatchingEvaluator]] per model, and appends its line to the test log. Unknown strategies
    * fail before a game is played.
    */
  def run(
      options: VersusOptions,
      store: Path,
      player: Evaluator,
      opponentModel: Option[Evaluator],
      komi: Double
  ): Try[VersusOutcome] =
    val started = System.nanoTime
    for
      start <- Game.start(options.size, komi)
      _ <- knownStrategies(options.opponent, start)
      (games, batches) <- playGames(options, player, opponentModel, start)
      outcome = VersusOutcome(MatchResult(games), System.nanoTime - started, batches)
      _ <- appendToLog(store, options, komi, outcome)
    yield outcome

  /** A failure if the bot's strategies cannot choose the first move of `start`. */
  private def knownStrategies(opponent: Opponent, start: Game): Try[Unit] = opponent match
    case Opponent.Strategies(names) => StrategyPlayer(names).move(start, scala.util.Random(0L)).void
    case Opponent.Generation(_) => Success(())

  private def playGames(
      options: VersusOptions,
      player: Evaluator,
      opponentModel: Option[Evaluator],
      start: Game
  ): Try[(Seq[GameResult], MeanBatches)] =
    (options.opponent, opponentModel) match
      case (Opponent.Strategies(names), None) =>
        Using(BatchingEvaluator(player, options.parallel)) { players =>
          val bot = StrategyPlayer(names)
          playAll(options, start, SearchPlayer(players, options.simulations), bot).map(
            _ -> MeanBatches(players.meanBatch, 0.0)
          )
        }.flatten
      case (Opponent.Generation(_), Some(opponent)) =>
        Using.Manager { use =>
          val players = use(BatchingEvaluator(player, options.parallel))
          val opponents = use(BatchingEvaluator(opponent, options.parallel))
          playAll(
            options,
            start,
            SearchPlayer(players, options.simulations),
            SearchPlayer(opponents, options.simulations)
          ).map(_ -> MeanBatches(players.meanBatch, opponents.meanBatch))
        }.flatten
      case (opponent, _) =>
        Failure(IllegalArgumentException(s"no model for the opponent ${opponent.argument}"))

  /** Every game of `options` from `start`, in their order, `parallel` at a time; the player is
    * Black in the even ones. A search of its own per game: a search keeps no state between moves,
    * but a game must not wait for another one's.
    */
  private def playAll(
      options: VersusOptions,
      start: Game,
      player: => Player,
      opponent: => Player
  ): Try[Seq[GameResult]] =
    Parallel.games(0 until options.games, options.parallel) { number =>
      val playerIsBlack = number % 2 == 0
      val (black, white) = if playerIsBlack then (player, opponent) else (opponent, player)
      val playerColor = if playerIsBlack then Black else White
      MatchGame.play(black, white, start, gameSeed(options, number)).map(game =>
        GameResult(playerIsBlack, game.winner.contains(playerColor))
      )
    }.sequence

  private def appendToLog(
      store: Path,
      options: VersusOptions,
      komi: Double,
      outcome: VersusOutcome
  ): Try[Unit] =
    val line = outcome.logLine(options, komi, Instant.now).noSpaces
    Try(Files.createDirectories(logPath(store, options.size).getParent)).flatMap(_ =>
      Try(Files.writeString(
        logPath(store, options.size),
        s"$line\n",
        StandardCharsets.UTF_8,
        StandardOpenOption.CREATE,
        StandardOpenOption.APPEND
      )).void
    )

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
    Json.obj(
      "size" -> Json.fromInt(options.size),
      "player" -> Json.fromInt(options.generation),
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

  def report(options: VersusOptions, store: Path, device: Device, komi: Double): String =
    val half = options.games / 2
    val opponent = options.opponent match
      case Opponent.Generation(generation) => s"generation $generation"
      case Opponent.Strategies(names) => s"the bot ${names.mkString(",")}"
    val run = s"generation ${options.generation} against $opponent of size ${options.size}"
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
