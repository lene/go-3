package go3d.server.aws

import com.typesafe.scalalogging.LazyLogging
import software.amazon.awssdk.http.urlconnection.UrlConnectionHttpClient
import software.amazon.awssdk.regions.Region
import software.amazon.awssdk.services.s3.S3Client as AwsS3Client
import software.amazon.awssdk.services.s3.presigner.S3Presigner

import scala.util.{Failure, Success, Try}

/** S3 archival client for game JSON storage.
  *
  * Lazily initialised from environment; no-op when S3 not configured.
  * Uses UrlConnectionHttpClient (shares the dependency with DynamoDB).
  */
object S3Client extends LazyLogging:

  // built once per JVM from S3Config.fromEnv() on first use, as a warm Lambda wants
  private lazy val clients: Option[(AwsS3Client, S3Presigner, S3Config)] = fromEnv()

  val PresignedUrlExpiryMinutes: Int = 5

  /** Returns (client, presigner, config) when S3 is configured, None otherwise. */
  def get(): Option[(AwsS3Client, S3Presigner, S3Config)] = clients

  private def fromEnv(): Option[(AwsS3Client, S3Presigner, S3Config)] =
    S3Config.fromEnv() match
      case None =>
        logger.debug("S3 not configured (AWS_REGION not set or S3_ENABLED=false)")
        None
      case Some(config) =>
        Try(buildClients(config)) match
          case Success((client, presigner)) =>
            logger.info(s"S3 client initialised: region=${config.region}, bucket=${config.bucket}")
            Some((client, presigner, config))
          case Failure(e) =>
            logger.warn(s"Failed to initialise S3 client: ${e.getMessage}")
            None

  /** Uploads game JSON to S3 as archives/gameId.json with AES-256 server-side encryption and
    * verifies it arrived. Succeeds without uploading when S3 is not configured.
    */
  def archiveGame(gameId: String, gameJson: String): Try[Unit] =
    get().fold[Try[Unit]](Success(())) { case (client, presigner, config) =>
      go3d.server.service.S3GameArchive(client, presigner, config.bucket).store(gameId, gameJson)
        .map(_ => ())
    }

  /** Generate a pre-signed GET URL for an archived game (5-minute expiry).
    * Returns None when S3 is not configured or the object does not exist.
    */
  def generatePresignedUrl(gameId: String): Option[String] =
    get().flatMap { case (client, presigner, config) =>
      go3d.server.service.S3GameArchive(client, presigner, config.bucket).url(gameId).toOption
        .flatten
    }

  private def buildClients(config: S3Config): (AwsS3Client, S3Presigner) =
    val region = Region.of(config.region)
    val client = AwsS3Client.builder()
      .region(region)
      .httpClientBuilder(UrlConnectionHttpClient.builder())
      .build()
    val presigner = S3Presigner.builder()
      .region(region)
      .build()
    (client, presigner)
