package go3d.engine

import cats.syntax.all.*
import go3d.Komi
import go3d.engine.Cli.check
import org.rogach.scallop.*

import scala.util.Try

/** What a promotion match does: `games` games between the candidate for generation `generation`
  * of size `size` and the promoted generation before it, with `simulations` per move, from the
  * model store `modelStore` on `device`. The candidate is promoted when it wins more than
  * `threshold` games. `seed` and the game number make each game; `parallel` games are played at
  * the same time. With `resume`, the games that the candidate's progress file records already are
  * not played again, which finishes an interrupted match. The games are played at `komi`, or
  * without one at that of the candidate.
  */
final case class MatchOptions(
    size: Int,
    generation: Int,
    games: Int,
    simulations: Int,
    threshold: Int,
    seed: Long,
    parallel: Int,
    modelStore: String,
    device: Device,
    resume: Boolean,
    komi: Option[Double]
):
  /** The promoted generation that the candidate plays. */
  def opponent: Int = generation - 1

object MatchOptions:
  val DefaultGames: Int = 100

  /** The candidate must win more than this many games: the gating value of AlphaZero Go. */
  val DefaultThreshold: Int = 55

  val Usage: String =
    s"""Usage: sbt "engine/runMain go3d.engine.Match --size S --generation G [options]"
      |${Cli.SizeUsage}
      |  --generation G       the candidate in <store>/<size>/candidates/G/ plays generation G-1
      |  --games N            games, an even number: each side is Black in half (default 100)
      |  --simulations N      search simulations per move (default 200)
      |  --threshold N        the candidate is promoted with more than N wins (default 55)
      |  --komi K             komi of the games, a half-integer such as -3.5 (default: the
      |                       candidate's)
      |  --seed N             seed that reproduces a match: on the CPU, --parallel 1 (default 1)
      |  --parallel N         games played at the same time, sharing the models' batches
      |                       (default ${SelfPlayOptions.DefaultParallel}; 1 to reproduce a match)
      |${Cli.ModelStoreUsage}
      |${Cli.deviceUsage("the networks run")}
      |  --resume             play only the games that the candidate's progress file does not
      |                       record yet, to finish an interrupted match; unfinished games
      |                       go on""".stripMargin

  /** Whether `args` ask for the usage, as scallop's `--help` does. */
  def asksForHelp(args: Seq[String]): Boolean = Cli.asksForHelp(Arguments(args))

  /** The options in `args`, or the reason they are not valid. */
  def parse(args: Seq[String]): Either[String, MatchOptions] =
    Try(Arguments(args)).toEither.left.map(_.getMessage).flatMap { arguments =>
      for
        size <- Cli.size(arguments.size())
        generation <- check(arguments.generation(), _ >= 1, "generation must be 1 or more")
        games <- Cli.evenGames(arguments.games())
        simulations <- Cli.positive(arguments.simulations(), "simulations")
        threshold <- check(
          arguments.threshold(),
          threshold => threshold >= 0 && threshold < games,
          s"threshold must be from 0 to ${games - 1}, below the games"
        )
        parallel <- Cli.positive(arguments.parallel(), "parallel")
        device <- Cli.device(arguments.device())
        komi <- arguments.komi.toOption.traverse(validKomi(_, size))
      yield MatchOptions(
        size,
        generation,
        games,
        simulations,
        threshold,
        arguments.seed(),
        parallel,
        arguments.modelStore(),
        device,
        arguments.resume(),
        komi
      )
    }

  private def validKomi(komi: Double, size: Int): Either[String, Double] =
    val most = Encoding.pointCount(size)
    Komi.validate(komi, size).toEither
      .leftMap(_ => s"komi must be a half-integer from -$most to $most, not $komi")

  /** The command line as scallop reads it; an error is thrown, for [[parse]] to return it. */
  private class Arguments(arguments: Seq[String]) extends GameArguments(arguments):
    val games = opt[Int](default = Some(DefaultGames))
    val threshold = opt[Int](default = Some(DefaultThreshold))
    val resume = opt[Boolean](default = Some(false))
    val komi = opt[Double]()
    verify()
