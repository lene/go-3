package go3d.engine

import cats.syntax.all.*
import go3d.client.MoveEngineError
import software.amazon.awssdk.core.sync.RequestBody
import software.amazon.awssdk.http.urlconnection.UrlConnectionHttpClient
import software.amazon.awssdk.services.s3.S3Client
import software.amazon.awssdk.services.s3.model.{
  GetObjectRequest, HeadObjectRequest, NoSuchKeyException, PutObjectRequest, S3Exception,
  ServerSideEncryption
}

import java.io.OutputStream
import java.nio.file.{Files, Path}
import java.security.{DigestInputStream, MessageDigest}
import java.util.HexFormat
import scala.jdk.CollectionConverters.*
import scala.util.{Failure, Success, Try, Using}

/** The keys that a publish uploaded, and those it skipped because the bucket has them already. */
final case class Published(uploaded: Seq[String], skipped: Seq[String])

/** The promoted part of a model store in an S3 bucket, under the keys of the local store
  * (`docs/model-contract.md`, Storage): `<size>/<g>/model.onnx`, `model.pt` and `training.json`,
  * and the match log `<size>/matches.jsonl`. Candidates and rejected candidates stay local.
  */
final class ModelBucket(client: S3Client):

  /** Uploads the promoted generations of `size` in the local store `store` and its match log to
    * `bucket`. A generation is immutable: a key the bucket has with the content of the local file
    * is skipped, and if any key has another content the publish uploads nothing and fails,
    * naming the keys. The match log replaces the one in the bucket, whose versioning keeps it.
    */
  def publish(store: Path, bucket: String, size: Int): Try[Published] =
    for
      files <- ModelBucket.generationFiles(store, size)
      remotes <- files.traverse(file => remote(bucket, file).map(file -> _))
      _ <- unchanged(bucket, remotes)
      uploads = remotes.collect { case (file, Remote.Missing) => file }
      skipped = remotes.collect { case (file, Remote.Same) => file }
      _ <- uploads.traverse(put(bucket, _))
      log <- ModelBucket.logFile(store, size).traverse(put(bucket, _))
    yield Published((uploads ++ log).map(_.key), skipped.map(_.key))

  /** Downloads the model of the promoted generation `generation` of `size` in `bucket` to the
    * file `to`, which must not exist yet. A missing model fails as a missing local one does.
    */
  def download(bucket: String, size: Int, generation: Int, to: Path): Try[Path] =
    val key = ModelBucket.modelKey(size, generation)
    val location = ModelBucket.uri(bucket, key)
    val request = GetObjectRequest.builder().bucket(bucket).key(key).build()
    Try(client.getObject(request, to)).map(_ => to).recoverWith {
      case _: NoSuchKeyException => Failure(MoveEngineError(s"no model at $location"))
      case error => Failure(MoveEngineError(s"model $location: ${error.getMessage}", error))
    }

  /** Whether `bucket` has the key of `file`, and with the content of `file`: S3's ETag of an
    * object uploaded in one part, as [[put]] does, is the MD5 of its content.
    */
  private def remote(bucket: String, file: ModelBucket.StoreFile): Try[Remote] =
    val request = HeadObjectRequest.builder().bucket(bucket).key(file.key).build()
    Try(Option(client.headObject(request).eTag())).flatMap { eTag =>
      ModelBucket.md5(file.path).map(md5 =>
        if eTag.exists(_.stripPrefix("\"").stripSuffix("\"").equalsIgnoreCase(md5)) then
          Remote.Same
        else Remote.Different
      )
    }.recover {
      case error: S3Exception if error.statusCode == ModelBucket.NotFound =>
        Remote.Missing
    }

  private def unchanged(bucket: String, remotes: Seq[(ModelBucket.StoreFile, Remote)]): Try[Unit] =
    remotes.collect { case (file, Remote.Different) => ModelBucket.uri(bucket, file.key) } match
      case Seq() => Success(())
      case different =>
        val keys = different.mkString(", ")
        val rule = "a promoted generation is never overwritten, nothing was uploaded"
        Failure(IllegalStateException(s"the bucket differs from the local store at $keys: $rule"))

  private def put(bucket: String, file: ModelBucket.StoreFile): Try[ModelBucket.StoreFile] =
    val request = PutObjectRequest.builder().bucket(bucket).key(file.key)
      .serverSideEncryption(ServerSideEncryption.AES256)
      .build()
    Try(client.putObject(request, RequestBody.fromFile(file.path))).map(_ => file)

/** Whether a key is in the bucket, with the content of the local file or another one. */
private enum Remote:
  case Missing, Same, Different

object ModelBucket:
  /** The prefix of a model store in a bucket, as in `--model-store s3://<bucket>`. */
  val Scheme: String = "s3://"

  val CheckpointFileName: String = "model.pt"
  val MetricsFileName: String = "training.json"

  /** The files of a promoted generation that are published, when they are there. */
  val GenerationFileNames: Seq[String] =
    Seq(OnnxModel.FileName, CheckpointFileName, MetricsFileName)

  private val NotFound: Int = 404
  private val BucketName = "[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]".r
  private val GenerationName = "[0-9]+".r

  /** A file of the local store and its key in the bucket. */
  final case class StoreFile(key: String, path: Path)

  /** A client with the credentials and region of the AWS SDK's default chain. */
  def defaultClient(): S3Client =
    S3Client.builder().httpClientBuilder(UrlConnectionHttpClient.builder()).build()

  /** Whether `name` is the name of an S3 bucket, without the `s3://`. */
  def isBucketName(name: String): Boolean = BucketName.matches(name)

  /** The part after `s3://` of the model store `store`, if it starts with it: a bucket, if
    * [[isBucketName]] says so.
    */
  def bucketOf(store: String): Option[String] =
    Option.when(store.startsWith(Scheme))(store.stripPrefix(Scheme).stripSuffix("/"))

  /** The key of the model of the promoted generation `generation` of `size`. */
  def modelKey(size: Int, generation: Int): String = s"$size/$generation/${OnnxModel.FileName}"

  def uri(bucket: String, key: String): String = s"$Scheme$bucket/$key"

  /** The published files of the promoted generations of `size` in `store`, in generation order:
    * every `<size>/<g>/` directory, not `candidates/` or `rejected/`.
    */
  def generationFiles(store: Path, size: Int): Try[Seq[StoreFile]] =
    val directory = store.resolve(size.toString)
    if !Files.isDirectory(directory) then
      Failure(IllegalStateException(s"no models of size $size in $directory"))
    else
      Using(Files.list(directory)) { entries =>
        entries.iterator.asScala.toList
          .filter(entry =>
            Files.isDirectory(entry) && GenerationName.matches(entry.getFileName.toString)
          )
          .sortBy(entry => BigInt(entry.getFileName.toString))
          .flatMap { generation =>
            GenerationFileNames.map(generation.resolve).filter(Files.isRegularFile(_)).map(file =>
              StoreFile(s"$size/${generation.getFileName}/${file.getFileName}", file)
            )
          }
      }

  /** The match log of `size` in `store`, if there is one. */
  def logFile(store: Path, size: Int): Option[StoreFile] =
    val path = Match.logPath(store, size)
    Option.when(Files.isRegularFile(path))(StoreFile(s"$size/${Match.LogFileName}", path))

  /** The MD5 of the content of `file`, in lower-case hex. */
  def md5(file: Path): Try[String] =
    Using(DigestInputStream(Files.newInputStream(file), MessageDigest.getInstance("MD5"))) {
      stream =>
        val _ = stream.transferTo(OutputStream.nullOutputStream())
        HexFormat.of().formatHex(stream.getMessageDigest.digest())
    }
