package go3d.engine

import go3d.Game
import go3d.client.{MoveEngineError, MoveEngineSettings}
import org.junit.jupiter.api.{Assertions, Test}
import org.scalatest.TryValues.*
import software.amazon.awssdk.services.s3.S3Client

import java.io.ByteArrayOutputStream
import java.nio.file.Files
import scala.util.{Success, Using}

class TestPublishOptions:

  private val required = Seq("--size", "5", "--bucket", "go3d-models-1-eu-central-1")

  private def failure(args: Seq[String]): String =
    PublishOptions.parse(args).fold(identity, options => Assertions.fail(options.toString))

  @Test def testDefaults(): Unit =
    Assertions.assertEquals(
      Right(PublishOptions(5, "go3d-models-1-eu-central-1", "models")),
      PublishOptions.parse(required)
    )

  @Test def testOptionsOfThePromotionLoop(): Unit =
    // as training/go3d_training/loop.py `command` builds them for a PublishStep: keep in sync
    val loop = "--model-store /store/models --bucket go3d-models-1-eu-central-1 --size 7"
    Assertions.assertEquals(
      Right(PublishOptions(7, "go3d-models-1-eu-central-1", "/store/models")),
      PublishOptions.parse(loop.split(" ").toSeq)
    )

  @Test def testBucketIsANameWithoutTheScheme(): Unit =
    val message = failure(Seq("--size", "5", "--bucket", "s3://go3d-models"))
    Assertions.assertTrue(message.contains("s3://go3d-models"), message)
    Assertions.assertTrue(failure(Seq("--size", "5", "--bucket", "Models")).contains("bucket"))

  @Test def testBucketAndSizeAreRequired(): Unit =
    Assertions.assertTrue(failure(Seq("--size", "5")).contains("bucket"))
    Assertions.assertTrue(failure(Seq("--bucket", "go3d-models")).contains("size"))

  @Test def testSizesElevenAndThirteenArePublished(): Unit =
    Seq(11, 13).foreach { size =>
      Assertions.assertEquals(
        Right(size),
        PublishOptions.parse(Seq("--size", size.toString, "--bucket", "go3d-models")).map(_.size)
      )
    }

  @Test def testOtherSizesAreRefused(): Unit =
    val message = failure(Seq("--size", "15", "--bucket", "go3d-models"))
    Assertions.assertTrue(message.contains("5, 7, 9, 11, 13"), message)

  @Test def testBadOptionsExitWithoutAClient(): Unit =
    val code = Console.withErr(ByteArrayOutputStream())(
      PublishModels.execute(Seq("--size", "4", "--bucket", "go3d-models"), () => Assertions.fail())
    )
    Assertions.assertEquals(Cli.BadOptionsExitCode, code)

  @Test def testHelpPrintsTheUsage(): Unit =
    val out = ByteArrayOutputStream()
    Assertions.assertEquals(0, Console.withOut(out)(PublishModels.execute(Seq("--help"))))
    Assertions.assertTrue(out.toString.contains("--bucket B"), out.toString)

  @Test def testStoreWithoutTheSizeHasNothingToPublish(): Unit =
    val store = Files.createTempDirectory("models")
    val error = ModelBucket.generationFiles(store, 5).failure.exception
    Files.delete(store)
    Assertions.assertTrue(error.getMessage.contains("no models of size 5"), error.getMessage)

  @Test def testBucketOfAStore(): Unit =
    Assertions.assertEquals(Some("b"), ModelBucket.bucketOf("s3://b"))
    Assertions.assertEquals(Some("b"), ModelBucket.bucketOf("s3://b/"))
    Assertions.assertEquals(None, ModelBucket.bucketOf("models"))

  @Test def testMd5OfAFile(): Unit =
    val file = Files.writeString(Files.createTempFile("md5", ".txt"), "abc")
    val md5 = ModelBucket.md5(file)
    Files.delete(file)
    Assertions.assertEquals(Success("900150983cd24fb0d6963f7d28e17f72"), md5)

  @Test def testDefaultClientBuildsWithARegion(): Unit =
    // one HTTP implementation must be chosen, or the SDK refuses to build any S3 command's client
    val property = "aws.region"
    val previous = Option(System.getProperty(property))
    val _ = System.setProperty(property, "eu-central-1")
    try Assertions.assertTrue(Using(ModelBucket.defaultClient())(_ => ()).isSuccess)
    finally
      val _ = previous.fold(System.clearProperty(property))(System.setProperty(property, _))

  private def bucketError(store: String, client: () => S3Client): String =
    val provider = ModelEngineProvider(client)
    val game = Game.start(5).success.value
    val error = provider.create("1", MoveEngineSettings(store, 4), game).failure.exception
    Assertions.assertInstanceOf(classOf[MoveEngineError], error)
    error.getMessage

  @Test def testStoreThatIsNotABucketIsRefusedNamingIt(): Unit =
    for store <- Seq("s3://", "s3://b/prefix", "s3://Models") do
      val message = bucketError(store, () => Assertions.fail[S3Client]("no client wanted"))
      Assertions.assertTrue(message.contains(s"model store $store is not s3://<bucket>"), message)

  @Test def testClientThatCannotBeBuiltNamesTheLocation(): Unit =
    val message = bucketError("s3://go3d-models", () => Assertions.fail[S3Client]("no region"))
    Assertions.assertTrue(message.contains("s3://go3d-models/5/1/model.onnx"), message)
    Assertions.assertTrue(message.contains("no region"), message)
