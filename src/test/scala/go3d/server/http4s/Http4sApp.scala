package go3d.server.http4s

import cats.effect.IO
import org.http4s.HttpApp

/** The routes of the http4s server, for suites outside this package that cannot see `httpApp`. */
object Http4sApp:
  def apply(): HttpApp[IO] = GoHttpService(0).httpApp
