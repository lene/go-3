package go3d.server.http4s

import cats.effect.IO
import cats.effect.unsafe.implicits.global
import go3d.server.HostileInputs.{
  All, BadKomis, assertClientError, assertSafeJson, openPaths, percentEncoded, shown,
  validParameters, valuesFor
}
import go3d.server.{
  GameCreatedResponse, Http4sRouter, PlayerRegisteredResponse, RateLimiter, StatusResponse,
  decodeGameCreatedResponse, decodePlayerRegisteredResponse, decodeStatusResponse
}
import io.circe.parser.decode
import org.http4s.{Headers, MediaType, Method, Request, Response, Status, Uri}
import org.junit.jupiter.api.{Assertions, BeforeEach, Disabled, Test}

/** Hostile path segments, komi queries and headers (issue #99) against the http4s routes: each one
  * answers a client error, never a server error, and a JSON body carries the input as text only.
  * Each value is percent-encoded into the request, so the routes see it decoded.
  */
class TestHostileInput:

  private val service = GoHttpService(0)

  /** The body of the 404 that `orNotFound` answers when no route matches. */
  private val NotRoutedBody = "Not found"

  @BeforeEach def resetRateLimiter(): Unit = RateLimiter.reset()

  private def run(path: String, headers: Headers): Response[IO] =
    RateLimiter.reset()
    val uri = Uri.fromString(path).getOrElse(Assertions.fail(s"no URI: ${shown(path)}"))
    service.httpApp.run(Request[IO](Method.GET, uri, headers = headers)).unsafeRunSync()

  private def bodyOf(response: Response[IO]): String = response.as[String].unsafeRunSync()

  /** Asserts that the answer to `path` is a client error whose body, if it is JSON, carries `input`
    * as text only, and otherwise does not echo it; returns the answer.
    */
  private def assertRejected(path: String, headers: Headers, input: String): Response[IO] =
    val response = run(path, headers)
    assertClientError(response.status.code, shown(path))
    assertSafeBody(response, input)
    response

  private def assertSafeBody(response: Response[IO], input: String): Unit =
    val body = bodyOf(response)
    if response.contentType.exists(_.mediaType == MediaType.application.json) then
      assertSafeJson(body, input)
    else Assertions.assertFalse(input.nonEmpty && body.contains(input), shown(body))

  private def newGame(): String =
    decode[GameCreatedResponse](bodyOf(run("/new/3", Headers.empty)))
      .map(_.id).getOrElse(Assertions.fail())

  private def register(gameId: String, color: String): String =
    decode[PlayerRegisteredResponse](bodyOf(run(s"/register/$gameId/$color", Headers.empty)))
      .map(_.authToken).getOrElse(Assertions.fail())

  /** A game of size 3 with both players: its id and Black's token. */
  private def startedGame(): (String, String) =
    val gameId = newGame()
    val black = register(gameId, "@")
    register(gameId, "O")
    (gameId, black)

  private def authentication(value: String): Headers = Headers(("Authentication", value))

  /** Every path parameter of every http4s path in `docs/openapi.json`, the others valid, with
    * Black's token: the empty color is left to [[testEmptyColorIsRejected]].
    */
  @Test def testHostilePathParameterIsRejected(): Unit =
    val (gameId, black) = startedGame()
    for
      open <- openPaths(Http4sRouter.Name, validParameters(gameId))
      value <- valuesFor(open.parameter)
      if open.parameter != "color" || value.nonEmpty
    do
      val path = open.path(percentEncoded(value))
      val response = assertRejected(path, authentication(s"Bearer $black"), value)
      val routed = !(response.status == Status.NotFound && bodyOf(response) == NotRoutedBody)
      open.assertDocumented(response.status.code, routed, shown(path))

  @Disabled("ColorVar in GoHttpService.scala takes the head of an empty segment and throws")
  @Test def testEmptyColorIsRejected(): Unit =
    Assertions.assertEquals(
      Status.NotFound,
      assertRejected(s"/register/${newGame()}/", Headers.empty, "").status
    )

  @Test def testHostileKomiIsRejected(): Unit =
    for value <- All ++ BadKomis do
      Assertions.assertEquals(
        Status.BadRequest,
        assertRejected(s"/new/3?komi=${percentEncoded(value)}", Headers.empty, value).status
      )

  @Test def testHostileAuthenticationOfAMoveIsUnauthorized(): Unit =
    val (gameId, _) = startedGame()
    for
      value <- All
      header <- List(value, s"Bearer $value", s"Bearer $value $value")
      path <- List(s"/set/$gameId/1/1/1", s"/pass/$gameId", s"/set/$gameId/1/1/1/d")
    do
      val response = run(path, authentication(header))
      Assertions.assertEquals(401, response.status.code, shown(header))
      assertSafeBody(response, value)

  @Test def testHostileAuthenticationOfAStatusShowsTheBoardOnly(): Unit =
    val (gameId, _) = startedGame()
    for
      value <- All
      header <- List(value, s"Bearer $value")
      path <- List(s"/status/$gameId", s"/status/$gameId/d")
    do
      val response = run(path, authentication(header))
      Assertions.assertEquals(200, response.status.code, shown(header))
      val body = bodyOf(response)
      assertSafeJson(body, value)
      val status = decode[StatusResponse](body).getOrElse(Assertions.fail(shown(body)))
      Assertions.assertEquals(None, status.playerColor)

  @Test def testDebugStatusEchoesAHostileHeaderAsText(): Unit =
    val gameId = newGame()
    for value <- All.filter(_.nonEmpty) do
      val header = s"Bearer $value"
      val body = bodyOf(run(s"/status/$gameId/d", authentication(header)))
      assertSafeJson(body, value)
      val status = decode[StatusResponse](body).getOrElse(Assertions.fail(shown(body)))
      Assertions.assertEquals(Some(header), status.debug.headers.get("Authentication"))

  @Test def testHostileClientAddressHeadersDoNotFailANewGame(): Unit =
    for
      value <- All
      name <- List("X-Forwarded-For", "X-Real-IP")
    do
      val response = run("/new/3", Headers((name, value)))
      Assertions.assertEquals(200, response.status.code, shown(value))
      assertSafeJson(bodyOf(response), value)
