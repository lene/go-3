package go3d.engine

import go3d.engine.Cli.check
import org.rogach.scallop.*
import software.amazon.awssdk.services.s3.S3Client

import java.nio.file.Paths
import scala.util.{Try, Using}

/** Publishes the promoted generations of a size and its match log from a local model store to
  * the model bucket ([[ModelBucket]], `docs/model-contract.md`, Storage):
  *
  * {{{
  * sbt "engine/runMain go3d.engine.PublishModels --size 5 --bucket go3d-models-..."
  * }}}
  *
  * Credentials and region come from the AWS SDK's default chain. The report lists the keys
  * uploaded and those skipped because the bucket has them already. Options that are not valid
  * exit with [[Cli.BadOptionsExitCode]]; a key of a promoted generation whose content differs
  * from the local file, or a failing S3 call, exits with [[Cli.FailureExitCode]].
  */
object PublishModels:
  def main(args: Array[String]): Unit = Cli.exit(execute(args.toIndexedSeq))

  /** Publishes with the options in `args` and a client of the default chain; the exit code. */
  def execute(args: Seq[String]): Int = execute(args, () => ModelBucket.defaultClient())

  /** Publishes with the options in `args` and a client from `client`; the exit code. */
  def execute(args: Seq[String], client: () => S3Client): Int =
    Cli.execute(PublishOptions.Usage, PublishOptions.asksForHelp(args), PublishOptions.parse(args))(
      options => publish(options, client).map(report(options, _))
    )

  private def publish(options: PublishOptions, client: () => S3Client): Try[Published] =
    Using(client()) { client =>
      ModelBucket(client).publish(Paths.get(options.modelStore), options.bucket, options.size)
    }.flatten

  /** One line per key uploaded or skipped, and the counts. */
  def report(options: PublishOptions, published: Published): String =
    def uri(key: String) = ModelBucket.uri(options.bucket, key)
    val uploaded = published.uploaded.map(key => s"uploaded ${uri(key)}")
    val skipped = published.skipped.map(key => s"skipped ${uri(key)}: in the bucket already")
    val counts = s"${published.uploaded.length} uploaded, ${published.skipped.length} skipped"
    val total = s"size ${options.size} of ${options.modelStore} to ${uri("")}: $counts"
    (uploaded ++ skipped :+ total).mkString("\n")

/** What [[PublishModels]] does: publish the promoted generations of `size` and its match log
  * from the local model store `modelStore` to `bucket`.
  */
final case class PublishOptions(size: Int, bucket: String, modelStore: String)

object PublishOptions:
  val Usage: String =
    s"""Usage: sbt "engine/runMain go3d.engine.PublishModels --size S --bucket B [options]"
      |  --size ${SelfPlayOptions.Sizes.mkString("|")}         board size
      |  --bucket B           the model bucket, e.g. the Terraform output model_bucket_name
      |  --model-store DIR    directory of the model generations (default models)""".stripMargin

  /** Whether `args` ask for the usage, as scallop's `--help` does. */
  def asksForHelp(args: Seq[String]): Boolean = Cli.asksForHelp(Arguments(args))

  /** The options in `args`, or the reason they are not valid. */
  def parse(args: Seq[String]): Either[String, PublishOptions] =
    Try(Arguments(args)).toEither.left.map(_.getMessage).flatMap { arguments =>
      val sizes = SelfPlayOptions.Sizes
      val bucket = arguments.bucket()
      for
        size <-
          check(arguments.size(), sizes.contains, s"size must be one of ${sizes.mkString(", ")}")
        _ <- Either.cond(
          ModelBucket.isBucketName(bucket),
          (),
          s"bucket must be the name of an S3 bucket, without s3://, not $bucket"
        )
      yield PublishOptions(size, bucket, arguments.modelStore())
    }

  /** The command line as scallop reads it; an error is thrown, for [[parse]] to return it. */
  private class Arguments(arguments: Seq[String]) extends ScallopConf(arguments):
    val size = opt[Int](required = true)
    val bucket = opt[String](required = true)
    val modelStore = opt[String](default = Some(SelfPlayOptions.DefaultModelStore))
    verify()

    @SuppressWarnings(Array("org.wartremover.warts.Throw"))
    override def onError(e: Throwable): Unit = throw e
