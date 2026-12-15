package go3d.engine

import go3d.engine.Cli.check
import org.rogach.scallop.*

import scala.util.Try

/** The opponent of a test match: another promoted generation, or a `SetStrategy` bot that
  * narrows its moves down with the strategies `names`, in their order.
  */
enum Opponent:
  case Generation(generation: Int)
  case Strategies(names: Seq[String])

  /** The opponent as `--opponent` gives it: the generation's number, or the strategies with
    * commas in between.
    */
  def argument: String = this match
    case Generation(generation) => generation.toString
    case Strategies(names) => names.mkString(",")

object Opponent:
  /** The opponent of `--opponent`: a number is a generation, anything else a list of strategies
    * with commas in between.
    */
  def parse(argument: String): Either[String, Opponent] =
    val names = argument.split(",", -1).map(_.trim).toSeq
    if argument.nonEmpty && argument.forall(_.isDigit) then
      argument.toIntOption.map(Generation(_)).toRight(s"generation $argument is too large")
    else if names.isEmpty || names.exists(_.isEmpty) then
      Left(s"opponent '$argument' is neither a generation nor strategies with commas in between")
    else Right(Strategies(names))

/** What a test match does: `games` games of the promoted generation `generation` of size `size`
  * against `opponent`, with `simulations` per move for each generation, from the model store
  * `modelStore` on `device`. `seed` and the game number make each game; `parallel` games are
  * played at the same time.
  */
final case class VersusOptions(
    size: Int,
    generation: Int,
    opponent: Opponent,
    games: Int,
    simulations: Int,
    seed: Long,
    parallel: Int,
    modelStore: String,
    device: Device
)

object VersusOptions:
  val DefaultGames: Int = 10

  val Usage: String =
    s"""Usage: sbt "engine/runMain go3d.engine.Versus --size S --generation G --opponent O [opts]"
      |  --size ${SelfPlayOptions.Sizes.mkString("|")}         board size
      |  --generation G       the promoted generation in <store>/<size>/G/ that plays
      |  --opponent O         another promoted generation, e.g. 0, or SetStrategy bots with
      |                       commas in between, e.g. closestToCenter,maximizeOwnLiberties
      |  --games N            games, an even number: each side is Black in half (default 10)
      |  --simulations N      search simulations per move of a generation (default 200)
      |  --seed N             seed that reproduces a test match: on the CPU, --parallel 1
      |                       (default 1)
      |  --parallel N         games played at the same time, sharing the models' batches
      |                       (default ${SelfPlayOptions.DefaultParallel})
      |  --model-store DIR    directory of the model generations (default models)
      |  --device cuda|cpu    where the networks run; cuda falls back to the CPU with a warning
      |                       when the CUDA provider cannot load (default cuda)""".stripMargin

  /** Whether `args` ask for the usage, as scallop's `--help` does. */
  def asksForHelp(args: Seq[String]): Boolean = Cli.asksForHelp(Arguments(args))

  /** The options in `args`, or the reason they are not valid. */
  def parse(args: Seq[String]): Either[String, VersusOptions] =
    Try(Arguments(args)).toEither.left.map(_.getMessage).flatMap { arguments =>
      val sizes = SelfPlayOptions.Sizes
      for
        size <-
          check(arguments.size(), sizes.contains, s"size must be one of ${sizes.mkString(", ")}")
        generation <- check(arguments.generation(), _ >= 0, "generation must be 0 or more")
        opponent <- Opponent.parse(arguments.opponent())
        _ <- opponent match
          case Opponent.Generation(other) if other == generation =>
            Left(s"generation $generation cannot play itself")
          case _ => Right(())
        games <- check(
          arguments.games(),
          games => games >= 2 && games % 2 == 0,
          "games must be an even number from 2"
        )
        simulations <- check(arguments.simulations(), _ >= 1, "simulations must be 1 or more")
        parallel <- check(arguments.parallel(), _ >= 1, "parallel must be 1 or more")
        device <- Device.named(arguments.device()).toRight(
          s"device ${arguments.device()} is not one of cuda and cpu"
        )
      yield VersusOptions(
        size,
        generation,
        opponent,
        games,
        simulations,
        arguments.seed(),
        parallel,
        arguments.modelStore(),
        device
      )
    }

  /** The command line as scallop reads it; an error is thrown, for [[parse]] to return it. */
  private class Arguments(arguments: Seq[String]) extends ScallopConf(arguments):
    val size = opt[Int](required = true)
    val generation = opt[Int](required = true)
    val opponent = opt[String](required = true)
    val games = opt[Int](default = Some(DefaultGames))
    val simulations = opt[Int](default = Some(SelfPlayOptions.DefaultSimulations))
    val seed = opt[Long](default = Some(SelfPlayOptions.DefaultSeed))
    val parallel = opt[Int](default = Some(SelfPlayOptions.DefaultParallel))
    val modelStore = opt[String](default = Some(SelfPlayOptions.DefaultModelStore))
    val device = opt[String](default = Some(SelfPlayOptions.DefaultDevice.name))
    verify()

    @SuppressWarnings(Array("org.wartremover.warts.Throw"))
    override def onError(e: Throwable): Unit = throw e
