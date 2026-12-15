package go3d.server

import ch.qos.logback.classic.Level
import go3d.server.service.LogCapture
import io.circe.Json
import io.circe.parser.parse
import org.junit.jupiter.api.Assertions

import java.time.Instant
import scala.util.Try

/** Checks of the [[AccessLog]] lines, the same on every server. */
object AccessLogAssertions:

  /** The result of `action` and the access lines logged while it ran. */
  def accessLinesDuring[T](action: => T): (T, List[String]) =
    LogCapture.messagesDuring(AccessLog.LoggerName, Level.INFO)(action)

  /** The one line of `lines` from `ip`, parsed, after checking the fields every access line has:
    * `time`, `method`, `path`, `status` and `durationMs`. Other suites can log meanwhile, so the
    * caller picks its line by an IP that only it uses.
    */
  def lineFrom(ip: String, lines: List[String]): Json =
    lines.flatMap(parse(_).toOption).filter(_.hcursor.get[String]("ip").contains(ip)) match
      case List(line) =>
        val fields = line.hcursor
        Assertions.assertTrue(
          fields.get[String]("time").toTry.flatMap(t => Try(Instant.parse(t))).isSuccess,
          line.noSpaces
        )
        Assertions.assertTrue(fields.get[String]("method").isRight, line.noSpaces)
        Assertions.assertTrue(fields.get[String]("path").exists(_.startsWith("/")), line.noSpaces)
        Assertions.assertTrue(fields.get[Int]("status").isRight, line.noSpaces)
        Assertions.assertTrue(fields.get[Long]("durationMs").exists(_ >= 0), line.noSpaces)
        line
      case _ => Assertions.fail(s"not one access line from $ip: $lines")
