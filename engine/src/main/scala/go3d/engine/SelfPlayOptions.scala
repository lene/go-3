package go3d.engine

import go3d.engine.Cli.check
import org.rogach.scallop.*

import scala.util.Try

/** What a self-play run does: `games` games of generation `generation` of size `size` against
  * itself, with `simulations` per move, from the model store `modelStore` on `device`. The
  * records go to `<out>/<size>/<generation>/`; `seed` and the game number make each game.
  * `parallel` games are played at the same time, their positions evaluated in batches. With
  * `resume`, the games whose record exists already are not played again, which finishes an
  * interrupted run.
  */
final case class SelfPlayOptions(
    size: Int,
    generation: Int,
    games: Int,
    simulations: Int,
    seed: Long,
    parallel: Int,
    modelStore: String,
    out: String,
    device: Device,
    resume: Boolean
)

object SelfPlayOptions:
  val DefaultSimulations: Int = 200
  val DefaultSeed: Long = 1L
  val DefaultModelStore: String = "models"
  val DefaultOut: String = "selfplay"
  val DefaultDevice: Device = Device.Cuda

  /** The games played at the same time, sharing a batch of the network per model, on every
    * size: the most games per hour measured, on size-5 self-play on the RTX A1000 within ten cores
    * (`docs/development.md`).
    */
  val DefaultParallel: Int = 32

  val Usage: String =
    s"""Usage: sbt "engine/runMain go3d.engine.SelfPlay --size S --generation G --games N [options]"
      |${Cli.SizeUsage}
      |  --generation G       the model generation that plays itself
      |  --games N            games to play, from 1
      |  --simulations N      search simulations per move (default 200)
      |  --seed N             seed that reproduces a run on the CPU with --parallel 1 (default 1)
      |  --parallel N         games played at the same time, sharing the model's batches
      |                       (default $DefaultParallel; 1 to reproduce a run)
      |${Cli.ModelStoreUsage}
      |  --out DIR            records go to DIR/<size>/<generation>/ (default selfplay)
      |${Cli.deviceUsage("the network runs")}
      |  --resume             play only the games of the run whose record does not exist yet,
      |                       to finish an interrupted run; unfinished games go on""".stripMargin

  /** Whether `args` ask for the usage, as scallop's `--help` does. */
  def asksForHelp(args: Seq[String]): Boolean = Cli.asksForHelp(Arguments(args))

  /** The options in `args`, or the reason they are not valid. */
  def parse(args: Seq[String]): Either[String, SelfPlayOptions] =
    Try(Arguments(args)).toEither.left.map(_.getMessage).flatMap { arguments =>
      for
        size <- Cli.size(arguments.size())
        generation <- check(arguments.generation(), _ >= 0, "generation must be 0 or more")
        games <- Cli.positive(arguments.games(), "games")
        simulations <- Cli.positive(arguments.simulations(), "simulations")
        parallel <- Cli.positive(arguments.parallel(), "parallel")
        device <- Cli.device(arguments.device())
      yield SelfPlayOptions(
        size,
        generation,
        games,
        simulations,
        arguments.seed(),
        parallel,
        arguments.modelStore(),
        arguments.out(),
        device,
        arguments.resume()
      )
    }

  /** The command line as scallop reads it; an error is thrown, for [[parse]] to return it. */
  private class Arguments(arguments: Seq[String]) extends GameArguments(arguments):
    val games = opt[Int](required = true)
    val out = opt[String](default = Some(DefaultOut))
    val resume = opt[Boolean](default = Some(false))
    verify()
