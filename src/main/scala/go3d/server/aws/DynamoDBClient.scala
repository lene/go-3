package go3d.server.aws

import com.typesafe.scalalogging.LazyLogging
import software.amazon.awssdk.regions.Region
import software.amazon.awssdk.services.dynamodb.DynamoDbClient
import software.amazon.awssdk.http.urlconnection.UrlConnectionHttpClient

import scala.util.{Failure, Success, Try}

/** Manages the lifecycle of the AWS DynamoDB client.
  * Initialised lazily on first use; no-op when DynamoDB is not configured.
  */
object DynamoDBClient extends LazyLogging:

  // built once per JVM from DynamoDBConfig.fromEnv() on first use, as a warm Lambda wants
  private lazy val clientAndConfig: Option[(DynamoDbClient, DynamoDBConfig)] = fromEnv()

  /** Returns (client, config) when DynamoDB is configured, None otherwise. */
  def get(): Option[(DynamoDbClient, DynamoDBConfig)] = clientAndConfig

  private def fromEnv(): Option[(DynamoDbClient, DynamoDBConfig)] =
    DynamoDBConfig.fromEnv() match
      case None =>
        logger.debug("DynamoDB not configured (AWS_REGION not set or DYNAMODB_ENABLED=false)")
        None
      case Some(config) =>
        Try(buildClient(config)) match
          case Success(client) =>
            val tables = s"games=${config.gamesTable}, players=${config.playersTable}"
            logger.info(s"DynamoDB client initialised: region=${config.region}, $tables")
            Some((client, config))
          case Failure(e) =>
            logger.warn(s"Failed to initialise DynamoDB client: ${e.getMessage}")
            None

  private def buildClient(config: DynamoDBConfig): DynamoDbClient =
    DynamoDbClient.builder()
      .region(Region.of(config.region))
      .httpClientBuilder(UrlConnectionHttpClient.builder())
      .build()
