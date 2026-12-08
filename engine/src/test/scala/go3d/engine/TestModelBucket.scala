package go3d.engine

import go3d.{Game, Move, Pass}
import go3d.client.{MoveEngineError, MoveEngineSettings}
import org.junit.jupiter.api.{AfterEach, Assertions, Assumptions, BeforeEach, Test}
import org.scalatest.TryValues.*
import software.amazon.awssdk.auth.credentials.{AwsBasicCredentials, StaticCredentialsProvider}
import software.amazon.awssdk.core.sync.RequestBody
import software.amazon.awssdk.http.urlconnection.UrlConnectionHttpClient
import software.amazon.awssdk.regions.Region
import software.amazon.awssdk.services.s3.S3Client
import software.amazon.awssdk.services.s3.model.{
  CreateBucketRequest, DeleteBucketRequest, DeleteObjectRequest, GetObjectRequest,
  ListObjectsV2Request, PutObjectRequest
}

import java.io.ByteArrayOutputStream
import java.net.URI
import java.nio.charset.StandardCharsets
import java.nio.file.{Files, Path}
import java.util.Comparator
import scala.jdk.CollectionConverters.*
import scala.util.{Try, Using}

/** Runs [[ModelBucket]], [[PublishModels]] and the `s3://` store of [[ModelEngineProvider]]
  * against S3Mock (`adobe/s3mock`) at the endpoint in `S3_TEST_ENDPOINT`, which CI sets; skipped
  * when the variable is not set, as `TestS3GameArchive` is. Every test gets its own bucket and a
  * local store with generations 0 and 1 of size 5, the match log, a candidate and a rejected one.
  */
class TestModelBucket:
  private val endpoint = sys.env.get("S3_TEST_ENDPOINT")
  private val bucket = "go3d-models-test-" + java.util.UUID.randomUUID().toString
  private val store = Files.createTempDirectory("models")

  /** A new client of S3Mock: the publish and the provider close the clients they get. */
  private def newClient(): S3Client =
    S3Client.builder()
      .endpointOverride(URI.create(endpoint.getOrElse("http://localhost:9090")))
      .region(Region.EU_CENTRAL_1)
      .forcePathStyle(true)
      .credentialsProvider(
        StaticCredentialsProvider.create(AwsBasicCredentials.create("local", "local"))
      )
      .httpClientBuilder(UrlConnectionHttpClient.builder())
      .build()

  private lazy val client: S3Client = newClient()

  private val generationKeys =
    for generation <- Seq(0, 1); name <- ModelBucket.GenerationFileNames
    yield s"5/$generation/$name"

  private val logKey = "5/matches.jsonl"

  private def write(path: Path, content: String): Unit =
    Files.createDirectories(path.getParent)
    val _ = Files.writeString(path, content)

  /** Generation `generation` with the fixture model, a checkpoint and training metrics. */
  private def writeGeneration(directory: Path, generation: Int): Unit =
    Files.createDirectories(directory)
    val _ = Files.copy(fixtureModelPath, directory.resolve(OnnxModel.FileName))
    write(directory.resolve(ModelBucket.CheckpointFileName), s"checkpoint $generation")
    write(directory.resolve(ModelBucket.MetricsFileName), s"""{"generation": $generation}""")

  private def publish(): Try[Published] =
    Using(newClient())(ModelBucket(_).publish(store, bucket, 5)).flatten

  private def keys: Set[String] =
    client.listObjectsV2(ListObjectsV2Request.builder().bucket(bucket).build())
      .contents().asScala.map(_.key()).toSet

  private def content(key: String): String =
    client.getObjectAsBytes(GetObjectRequest.builder().bucket(bucket).key(key).build())
      .asString(StandardCharsets.UTF_8)

  private def putObject(key: String, content: String): Unit =
    val _ = client.putObject(
      PutObjectRequest.builder().bucket(bucket).key(key).build(),
      RequestBody.fromString(content)
    )

  private def provider = ModelEngineProvider(() => newClient())

  private def settings = MoveEngineSettings(s"s3://$bucket", 4)

  @BeforeEach def createBucketAndStore(): Unit =
    Assumptions.assumeTrue(endpoint.isDefined, "S3_TEST_ENDPOINT is not set")
    val _ = client.createBucket(CreateBucketRequest.builder().bucket(bucket).build())
    writeGeneration(OnnxModel.generationDir(store, 5, 0), 0)
    writeGeneration(OnnxModel.generationDir(store, 5, 1), 1)
    write(Match.logPath(store, 5), "{\"generation\": 1}\n")
    writeGeneration(OnnxModel.candidateDir(store, 5, 2), 2)
    writeGeneration(Match.rejectedDir(store, 5, 1, 1), 1)

  @AfterEach def deleteBucketAndStore(): Unit =
    Using(Files.walk(store))(_.sorted(Comparator.reverseOrder()).iterator.asScala.toList)
      .foreach(_.foreach(Files.delete))
    if endpoint.isDefined then
      Try {
        for key <- keys do
          client.deleteObject(DeleteObjectRequest.builder().bucket(bucket).key(key).build())
        client.deleteBucket(DeleteBucketRequest.builder().bucket(bucket).build())
      }
      client.close()

  @Test def testFirstPublishUploadsThePromotedGenerationsAndTheLog(): Unit =
    val published = publish().success.value
    Assertions.assertEquals(generationKeys :+ logKey, published.uploaded)
    Assertions.assertEquals(Seq(), published.skipped)
    Assertions.assertEquals((generationKeys :+ logKey).toSet, keys)
    Assertions.assertEquals("checkpoint 1", content("5/1/model.pt"))

  @Test def testGenerationWithoutMetricsPublishesItsOtherFiles(): Unit =
    // generation 0 comes from export-generation, which writes no training.json
    Files.delete(OnnxModel.generationDir(store, 5, 0).resolve(ModelBucket.MetricsFileName))
    publish().success.value
    Assertions.assertEquals((generationKeys :+ logKey).toSet - "5/0/training.json", keys)

  @Test def testRepublishUploadsNoGenerationAndReplacesTheLog(): Unit =
    publish().success.value
    write(Match.logPath(store, 5), "{\"generation\": 1}\n{\"generation\": 2}\n")
    val published = publish().success.value
    Assertions.assertEquals(Seq(logKey), published.uploaded)
    Assertions.assertEquals(generationKeys, published.skipped)
    Assertions.assertEquals("{\"generation\": 1}\n{\"generation\": 2}\n", content(logKey))

  @Test def testNewGenerationIsUploadedOnItsOwn(): Unit =
    publish().success.value
    writeGeneration(OnnxModel.generationDir(store, 5, 2), 2)
    val uploaded = publish().success.value.uploaded
    Assertions.assertEquals(
      ModelBucket.GenerationFileNames.map(name => s"5/2/$name") :+ logKey,
      uploaded
    )

  @Test def testDivergedGenerationFailsNamingTheKeyAndUploadsNothing(): Unit =
    putObject("5/1/model.onnx", "another model")
    val error = publish().failure.exception
    Assertions.assertTrue(error.getMessage.contains("5/1/model.onnx"), error.getMessage)
    Assertions.assertEquals(Set("5/1/model.onnx"), keys)
    Assertions.assertEquals("another model", content("5/1/model.onnx"))

  @Test def testDivergedGenerationExitsNonZero(): Unit =
    putObject("5/1/model.onnx", "another model")
    val args = Seq("--size", "5", "--bucket", bucket, "--model-store", store.toString)
    val err = ByteArrayOutputStream()
    val code = Console.withErr(err)(PublishModels.execute(args, () => newClient()))
    Assertions.assertEquals(Cli.FailureExitCode, code)
    Assertions.assertTrue(err.toString.contains(s"s3://$bucket/5/1/model.onnx"), err.toString)
    Assertions.assertEquals(Set("5/1/model.onnx"), keys)

  @Test def testPublishModelsPrintsTheKeys(): Unit =
    val args = Seq("--size", "5", "--bucket", bucket, "--model-store", store.toString)
    val out = ByteArrayOutputStream()
    val code = Console.withOut(out)(PublishModels.execute(args, () => newClient()))
    Assertions.assertEquals(0, code)
    Assertions.assertTrue(
      out.toString.contains(s"uploaded s3://$bucket/5/1/model.onnx"),
      out.toString
    )
    val again = ByteArrayOutputStream()
    Console.withOut(again)(PublishModels.execute(args, () => newClient()))
    val skipped = s"skipped s3://$bucket/5/1/model.onnx: in the bucket already"
    Assertions.assertTrue(again.toString.contains(skipped), again.toString)

  @Test def testMissingBucketFails(): Unit =
    val missing = Using(newClient())(ModelBucket(_).publish(store, bucket + "-missing", 5))
    Assertions.assertTrue(missing.flatten.isFailure)

  @Test def testBotClientPlaysAGenerationFromTheBucket(): Unit =
    publish().success.value
    val game = Game.start(5).success.value
    val move: Move | Pass =
      provider.create("1", settings, game).success.value.move(game).success.value
    Assertions.assertTrue(game.makeMove(move).isSuccess, move.toString)

  @Test def testMissingGenerationInTheBucketNamesItsKey(): Unit =
    publish().success.value
    val error = provider.create("7", settings, Game.start(5).success.value).failure.exception
    Assertions.assertInstanceOf(classOf[MoveEngineError], error)
    Assertions.assertTrue(
      error.getMessage.contains(s"no model at s3://$bucket/5/7/model.onnx"),
      error.getMessage
    )

  @Test def testModelForAnotherSizeInTheBucketNamesItsKey(): Unit =
    val _ = client.putObject(
      PutObjectRequest.builder().bucket(bucket).key("7/0/model.onnx").build(),
      RequestBody.fromFile(fixtureModelPath)
    )
    val error = provider.create("0", settings, Game.start(7).success.value).failure.exception
    Assertions.assertTrue(
      error.getMessage.contains(s"s3://$bucket/7/0/model.onnx"),
      error.getMessage
    )
    Assertions.assertTrue(
      error.getMessage.contains("board_size is 5, expected 7"),
      error.getMessage
    )

  @Test def testDownloadLeavesNoTemporaryFile(): Unit =
    publish().success.value
    val temp = Path.of(System.getProperty("java.io.tmpdir"))
    def downloads =
      Using(Files.list(temp))(_.iterator.asScala.map(_.getFileName.toString).filter(
        _.startsWith(ModelEngineProvider.DownloadPrefix)
      ).toSet).success.value
    val before = downloads
    provider.create("1", settings, Game.start(5).success.value).success.value
    provider.create("7", settings, Game.start(5).success.value).failure.exception
    Assertions.assertEquals(before, downloads)
