package go3d.engine

import org.rogach.scallop.*

import scala.util.{Failure, Success, Try}

/** What the engine's commands ([[SelfPlay]], [[Match]], [[Versus]], [[PublishModels]]) share:
  * the exit codes, `--help`, the option checks and usage lines, and the report or error of a run.
  */
object Cli:
  /** The board sizes of the engine, one network per size: `TRAINING_SIZES` in
    * `training/go3d_training/common.py`, which a test of the training pins this list to.
    */
  val Sizes: List[Int] = List(5, 7, 9, 11, 13)

  val FailureExitCode: Int = 1
  val BadOptionsExitCode: Int = 2

  /** Ends the JVM with `code`, unless it is 0. */
  def exit(code: Int): Unit = if code != 0 then sys.exit(code)

  /** Whether the command line that `arguments` reads asks for the usage, as scallop's `--help`
    * does.
    */
  def asksForHelp(arguments: => ScallopConf): Boolean =
    Try(arguments).failed.toOption.exists {
      case _: exceptions.Help => true
      case _ => false
    }

  /** Runs a command and returns its exit code: the `usage` if `helpAsked`, else `run` with the
    * `options`. Its report goes to stdout; options that are not valid, with the usage, and a
    * failed run go to stderr.
    */
  def execute[O](usage: String, helpAsked: Boolean, options: => Either[String, O])(
      run: O => Try[String]
  ): Int =
    if helpAsked then
      println(usage)
      0
    else
      options match
        case Left(message) =>
          Console.err.println(s"$message\n$usage")
          BadOptionsExitCode
        case Right(valid) =>
          run(valid) match
            case Success(report) =>
              println(report)
              0
            case Failure(error) =>
              Console.err.println(error.getMessage)
              FailureExitCode

  /** `value` if it is `valid`, else the `rule` it breaks. */
  def check(value: Int, valid: Int => Boolean, rule: String): Either[String, Int] =
    Either.cond(valid(value), value, s"$rule, not $value")

  /** `value` if it is a board size of the engine. */
  def size(value: Int): Either[String, Int] =
    check(value, Sizes.contains, s"size must be one of ${Sizes.mkString(", ")}")

  /** `value` of the option `name` if it is 1 or more. */
  def positive(value: Int, name: String): Either[String, Int] =
    check(value, _ >= 1, s"$name must be 1 or more")

  /** `value` if it is a number of match games: even, so that each side is Black in half. */
  def evenGames(value: Int): Either[String, Int] =
    check(value, games => games >= 2 && games % 2 == 0, "games must be an even number from 2")

  /** The device named `name`. */
  def device(name: String): Either[String, Device] =
    Device.named(name).toRight(s"device $name is not one of cuda and cpu")

  /** The usage lines of the options that the commands share. */
  val SizeUsage: String = s"  --size ${Sizes.mkString("|")}   board size"
  val ModelStoreUsage: String =
    "  --model-store DIR    directory of the model generations (default models)"

  /** The usage line of `--device`, where `networks` run. */
  def deviceUsage(networks: String): String =
    s"""  --device cuda|cpu    where $networks; cuda falls back to the CPU with a warning
       |                       when the CUDA provider cannot load (default cuda)""".stripMargin

/** The command line of a command that plays games with the models of a store, as scallop reads
  * it: the options they share. An error is thrown, for the command's `parse` to return it.
  */
abstract class GameArguments(arguments: Seq[String]) extends ScallopConf(arguments):
  val size = opt[Int](required = true)
  val generation = opt[Int](required = true)
  val simulations = opt[Int](default = Some(SelfPlayOptions.DefaultSimulations))
  val seed = opt[Long](default = Some(SelfPlayOptions.DefaultSeed))
  val parallel = opt[Int](default = Some(SelfPlayOptions.DefaultParallel))
  val modelStore = opt[String](default = Some(SelfPlayOptions.DefaultModelStore))
  val device = opt[String](default = Some(SelfPlayOptions.DefaultDevice.name))

  @SuppressWarnings(Array("org.wartremover.warts.Throw"))
  override def onError(e: Throwable): Unit = throw e
