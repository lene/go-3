package go3d.server

import com.typesafe.scalalogging.Logger
import io.circe.Json
import io.circe.syntax.*

import java.time.Instant

/** One JSON line per request, on the logger [[AccessLog.LoggerName]], which `logback.xml` writes
  * without a prefix so that CloudWatch Logs Insights discovers its fields. The line has no headers,
  * so the bearer token of the `Authentication` header never reaches the log.
  */
object AccessLog:
  val LoggerName = "go3d.access"

  /** The client IP when the request does not tell it. */
  val UnknownIp = "unknown"

  private val logger = Logger(LoggerName)

  /** Logs `time`, `ip`, `method`, `path`, `status` and `durationMs`, then the `extra` fields. */
  def log(
      ip: String,
      method: String,
      path: String,
      status: Int,
      durationMs: Long,
      extra: (String, Json)*
  ): Unit =
    val fields = List(
      "time" -> Instant.now().toString.asJson,
      "ip" -> ip.asJson,
      "method" -> method.asJson,
      "path" -> path.asJson,
      "status" -> status.asJson,
      "durationMs" -> durationMs.asJson
    ) ++ extra
    logger.info(Json.fromFields(fields).noSpaces)
