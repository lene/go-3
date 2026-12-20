package go3d.engine

import cats.syntax.all.*
import go3d.{Black, Game}

import java.nio.file.{Files, Path, Paths}
import scala.math.BigDecimal.RoundingMode
import scala.util.{Failure, Success, Try, Using}

/** Self-play: a model generation plays itself, and each game is written as a record for
  * training (`docs/self-play-records.md`).
  *
  * {{{
  * sbt "engine/runMain go3d.engine.SelfPlay --size 5 --generation 0 --games 4 --simulations 50"
  * }}}
  *
  * Every game starts at the komi of the model. The records go to
  * `<out>/<size>/<generation>/<game id>.json`, one when each game ends. At the end, the games and
  * moves played, the games per hour, the positions per network call, the time per simulation in
  * the network and in the engine, and Black's win rate are printed. Options that are not valid
  * exit with [[Cli.BadOptionsExitCode]], a model that does not load, a record of the run that
  * exists already (without `--resume`) or a game that fails with [[Cli.FailureExitCode]].
  * `--help` prints the usage.
  */
object SelfPlay:
  def main(args: Array[String]): Unit = Cli.exit(execute(args.toIndexedSeq))

  /** Runs self-play with the options in `args` and returns the exit code. */
  def execute(args: Seq[String]): Int =
    Cli.execute(
      SelfPlayOptions.Usage,
      SelfPlayOptions.asksForHelp(args),
      SelfPlayOptions.parse(args)
    )(playWithModel)

  /** Plays with the model of `options` and returns the report. */
  private def playWithModel(options: SelfPlayOptions): Try[String] =
    for
      store <- Try(Paths.get(options.modelStore))
      path = OnnxModel.path(store, options.size, options.generation)
      model <- OnnxModel.load(path, options.size, options.device)
      summary <- Using(model)(run(options, _, model.komi)).flatten
    yield summary.report(options, model.device)

  /** The directory of the records of a run with `options`. */
  def recordDir(options: SelfPlayOptions): Path =
    Paths.get(options.out).resolve(options.size.toString).resolve(options.generation.toString)

  /** Plays the games of `options` with `evaluator` from an empty board at `komi`, `parallel` at a
    * time, and writes a record when each game ends. The games share one [[BatchingEvaluator]], so
    * their positions reach `evaluator` in batches of up to `parallel`. A run whose records would
    * overwrite one that exists fails before it plays; with `resume` it plays only the games that
    * have no record, and says how many those are. Each move is saved when it is played, so that
    * `resume` also goes on in the middle of a game ([[UnfinishedGame]]).
    */
  def run(options: SelfPlayOptions, evaluator: Evaluator, komi: Double): Try[SelfPlaySummary] =
    val started = System.nanoTime
    for
      start <- Game.start(options.size, komi)
      numbers <- gamesToPlay(options)
      dir <- Try(Files.createDirectories(recordDir(options)))
      (games, meanBatch) <- Using(BatchingEvaluator(evaluator, options.parallel)) { batching =>
        val games = Parallel.games(numbers, options.parallel)(
          playAndWrite(options, batching, start, dir, _)
        ).sequence
        games.map(_ -> batching.meanBatch)
      }.flatten
    yield SelfPlaySummary(
      games,
      options.simulations,
      System.nanoTime - started,
      meanBatch,
      options.parallel
    )

  /** The id of game `number` of `options`: it depends only on their seed, size and generation. */
  private def gameId(options: SelfPlayOptions, number: Int): String =
    SelfPlayRecord.gameId(options.seed, options.size, options.generation, number)

  /** The numbers of the games of `options` to play: those without a record with `resume`, else
    * all of them, or a failure that names the first record, or file of an unfinished game, that
    * exists already.
    */
  private def gamesToPlay(options: SelfPlayOptions): Try[Seq[Int]] =
    Try(recordDir(options)).flatMap { dir =>
      val numbers = 0 until options.games
      def recordPath(number: Int): Path = SelfPlayRecord.path(dir, gameId(options, number))
      def movesPath(number: Int): Path = SelfPlayRecord.movesPath(dir, gameId(options, number))
      if options.resume then
        val missing = numbers.filterNot(number => Files.exists(recordPath(number)))
        val recorded = options.games - missing.length
        println(s"playing ${missing.length} of ${options.games} games, $recorded recorded already")
        UnfinishedGame.announce(missing.map(movesPath))
        Success(missing)
      else
        val paths = numbers.iterator.flatMap(number => Seq(recordPath(number), movesPath(number)))
        paths.find(Files.exists(_)).fold[Try[Seq[Int]]](
          Success(numbers)
        ) { path =>
          Failure(
            IllegalStateException(s"$path exists: choose another --seed or --out, or --resume")
          )
        }
    }

  private def playAndWrite(
      options: SelfPlayOptions,
      evaluator: Evaluator,
      start: Game,
      dir: Path,
      number: Int
  ): Try[GameSummary] =
    val seed = SelfPlayRecord.gameSeed(options.seed, options.size, options.generation, number)
    val id = gameId(options, number)
    val simulations = options.simulations
    val startNanos = System.nanoTime
    for
      saved <- UnfinishedGame.open(SelfPlayRecord.movesPath(dir, id), start, simulations, seed)
      save = (choice: SelfPlayMove) => saved.save(choice.move, choice.visits)
      played <- SelfPlayGame
        .play(evaluator, saved.game, saved.visits, simulations, saved.seed, save)
      record = SelfPlayRecord(
        options.generation,
        options.simulations,
        seed,
        played.game,
        played.visits
      )
      _ <- SelfPlayRecord.write(dir, id, record)
      _ <- saved.delete()
    yield GameSummary(
      played.game.moves.length - saved.game.moves.length,
      played.game.winner.contains(Black),
      played.searchNanos,
      played.networkNanos,
      startNanos,
      System.nanoTime
    )

/** What the report needs of one game: the moves that this run played, whether Black won, the time
  * spent in the search and, of that, in the network, and when it started and ended
  * (`System.nanoTime`).
  */
final case class GameSummary(
    moves: Int,
    blackWon: Boolean,
    searchNanos: Long,
    networkNanos: Long,
    startNanos: Long,
    endNanos: Long
)

/** The games of a run with `simulations` per move, the run's wall-clock time, the positions per
  * network call on average, and the `slots` (games at the same time) it played in.
  */
final case class SelfPlaySummary(
    games: Seq[GameSummary],
    simulations: Int,
    wallNanos: Long,
    meanBatch: Double,
    slots: Int
):
  /** How long the games ran after the last of them started: no game was left to fill a slot. */
  def tailNanos: Long =
    if games.isEmpty then 0L else games.map(_.endNanos).max - games.map(_.startNanos).max

  /** The share of the time of the slots in use (no more than there are games), from the first
    * game's start to the last one's end, in which a slot had no game: 0 when every slot was busy
    * all the time.
    */
  def idleSlotShare: Double =
    val first = games.map(_.startNanos).minOption.getOrElse(0L)
    val span = (games.map(_.endNanos).maxOption.getOrElse(0L) - first) *
      slots.min(games.length).toLong
    if span <= 0 then 0.0 else 1.0 - games.map(g => g.endNanos - g.startNanos).sum.toDouble / span

  def moves: Int = games.map(_.moves).sum

  def blackWins: Int = games.count(_.blackWon)

  /** The games per hour of wall-clock time. */
  def gamesPerHour: Double = SelfPlaySummary.perHour(games.length, wallNanos)

  /** The network's time per simulation in µs, summed over the games played at the same time. With
    * batching it includes the time a position waits for its batch.
    */
  def networkMicros: Double = perSimulation(games.map(_.networkNanos).sum)

  /** The rest of the time per simulation in µs: the tree search and the rules. */
  def engineMicros: Double = perSimulation(games.map(g => g.searchNanos - g.networkNanos).sum)

  private def perSimulation(nanos: Long): Double =
    nanos / 1000.0 / (moves.toLong * simulations).max(1L)

  def report(options: SelfPlayOptions, device: Device): String =
    val seconds = SelfPlaySummary.oneDecimal(wallNanos / 1e9)
    val network = SelfPlaySummary.oneDecimal(networkMicros)
    val engine = SelfPlaySummary.oneDecimal(engineMicros)
    val rate = SelfPlaySummary.oneDecimal(100.0 * blackWins / games.length.max(1))
    val perHour = SelfPlaySummary.oneDecimal(gamesPerHour)
    val batch = SelfPlaySummary.oneDecimal(meanBatch)
    val tail = SelfPlaySummary.oneDecimal(tailNanos / 1e9)
    val idle = SelfPlaySummary.oneDecimal(100.0 * idleSlotShare)
    val run = s"size ${options.size}, generation ${options.generation}, $simulations simulations"
    val time = "time per simulation, summed over the games played at the same time"
    Seq(
      s"$run on ${device.name}: ${games.length} games, $moves moves in $seconds s",
      s"records in ${SelfPlay.recordDir(options)}",
      s"$perHour games per hour, $batch positions per network call on average",
      s"$slots slots: $idle% of their time idle, the last game started $tail s before the end",
      s"$time: network (waiting for the batch included) $network µs, engine $engine µs",
      s"Black wins $blackWins of ${games.length} games ($rate%)"
    ).mkString("\n")

object SelfPlaySummary:
  /** `value` rounded to one decimal, for the report. */
  def oneDecimal(value: Double): String =
    BigDecimal(value).setScale(1, RoundingMode.HALF_UP).toString

  private val NanosPerHour = 3.6e12

  /** `count` per hour in `nanos` of wall-clock time: 0 in no time. */
  def perHour(count: Int, nanos: Long): Double =
    if nanos <= 0 then 0.0 else count * NanosPerHour / nanos
