package go3d.server.http4s

import cats.effect.IO
import go3d.server.AccessLog
import org.http4s.{HttpApp, Request}

/** Extract the client IP address from a request.
  *
  *  Prefers X-Forwarded-For (reverse proxy), then X-Real-IP, then the
  *  direct remote address.  Falls back to "unknown" when nothing is available.
  */
def clientIp(request: Request[IO]): String =
  val headers = request.headers.headers.map(h => h.name.toString.toLowerCase -> h.value).toMap
  headers.get("x-forwarded-for").flatMap(_.split(",").headOption).map(_.trim)
    .orElse(headers.get("x-real-ip"))
    .getOrElse(request.remoteAddr.map(_.toString).getOrElse(AccessLog.UnknownIp))

/** `app`, logging one [[AccessLog]] line per request with its client IP and duration. */
def accessLogged(app: HttpApp[IO]): HttpApp[IO] =
  HttpApp[IO] { request =>
    app(request).timed.flatMap { (duration, response) =>
      IO(AccessLog.log(
        clientIp(request),
        request.method.name,
        request.uri.path.renderString,
        response.status.code,
        duration.toMillis
      )).as(response)
    }
  }
