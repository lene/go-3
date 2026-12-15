package go3d.server.lambda

import com.amazonaws.services.lambda.runtime.events.{
  APIGatewayProxyRequestEvent, APIGatewayProxyResponseEvent
}
import go3d.server.HostileInputs.{
  All, BadKomis, assertClientError, assertSafeJson, openPaths, percentEncoded, shown,
  validParameters, valuesFor
}
import go3d.server.{
  GameCreatedResponse, LambdaRouter, PlayerRegisteredResponse, decodeGameCreatedResponse,
  decodePlayerRegisteredResponse
}
import go3d.server.service.{GameService, InMemoryGameArchive, InMemoryGameStore}
import io.circe.Json
import io.circe.parser.{decode, parse}
import org.junit.jupiter.api.{Assertions, Test}
import org.scalatest.TryValues.*

import scala.jdk.CollectionConverters._

/** Hostile path segments, komi queries and headers (issue #99) against the Lambda routes: each one
  * answers a client error, never a server error, with a JSON body that carries the input as text
  * only. API Gateway may hand over a path decoded or not, so each value is sent both raw and
  * percent-encoded.
  */
// The AWS Lambda API allows a null Context and LambdaHandler does not use it.
@SuppressWarnings(Array("org.wartremover.warts.Null"))
class TestLambdaHostileInput:

  private val handler =
    new LambdaHandler(Some(GameService(InMemoryGameStore(), InMemoryGameArchive(false))))

  private def request(path: String): APIGatewayProxyRequestEvent =
    new APIGatewayProxyRequestEvent().withPath(path).withHttpMethod("GET")

  private def call(event: APIGatewayProxyRequestEvent): APIGatewayProxyResponseEvent =
    handler.handleRequest(event, null)

  private def withAuthentication(path: String, header: String): APIGatewayProxyRequestEvent =
    request(path).withHeaders(Map("Authentication" -> header).asJava)

  /** `value` as API Gateway may hand it over in a path segment: raw and percent-encoded. */
  private def segments(value: String): List[String] = List(value, percentEncoded(value))

  /** Asserts that the answer to `event` is a client error with a JSON body that carries `input` as
    * text only; returns the answer.
    */
  private def assertRejected(
      event: APIGatewayProxyRequestEvent,
      input: String
  ): APIGatewayProxyResponseEvent =
    val response = call(event)
    assertClientError(response.getStatusCode, shown(event.getPath))
    assertSafeJson(response.getBody, input)
    response

  /** Whether a route matched `path`: the Lambda answers an unmatched path with this error. */
  private def routed(path: String, response: APIGatewayProxyResponseEvent): Boolean =
    val notRouted = Json.obj("error" -> Json.fromString(s"Not found: $path"))
    !(response.getStatusCode == 404 && parse(response.getBody) == Right(notRouted))

  private def newGame(): String =
    decode[GameCreatedResponse](call(request("/new/3")).getBody).toTry.success.value.id

  private def register(gameId: String, color: String): String =
    decode[PlayerRegisteredResponse](call(request(s"/register/$gameId/$color")).getBody)
      .toTry.success.value.authToken

  /** A game of size 3 with both players: its id and Black's token. */
  private def startedGame(): (String, String) =
    val gameId = newGame()
    val black = register(gameId, "@")
    register(gameId, "O")
    (gameId, black)

  /** Every path parameter of every Lambda path in `docs/openapi.json`, the others valid, with
    * Black's token. Without the empty value: the Lambda drops empty segments, which makes
    * `/status/{gameId}/` the valid `/status/{gameId}`.
    */
  @Test def testHostilePathParameterIsRejected(): Unit =
    val (gameId, black) = startedGame()
    for
      open <- openPaths(LambdaRouter.Name, validParameters(gameId))
      value <- valuesFor(open.parameter).filter(_.nonEmpty)
      segment <- segments(value)
    do
      val path = open.path(segment)
      val response = assertRejected(withAuthentication(path, s"Bearer $black"), value)
      open.assertDocumented(response.getStatusCode, routed(path, response), shown(path))

  @Test def testHostileKomiIsRejected(): Unit =
    for value <- All ++ BadKomis do
      val event = request("/new/3")
        .withMultiValueQueryStringParameters(Map("komi" -> List(value).asJava).asJava)
      Assertions.assertEquals(400, assertRejected(event, value).getStatusCode, shown(value))

  @Test def testHostileAuthenticationIsUnauthorized(): Unit =
    val (gameId, _) = startedGame()
    for
      value <- All
      header <- List(value, s"Bearer $value", s"Bearer $value $value")
      path <- List(s"/set/$gameId/1/1/1", s"/pass/$gameId", s"/status/$gameId")
    do
      val response = call(withAuthentication(path, header))
      Assertions.assertEquals(401, response.getStatusCode, shown(header))
      assertSafeJson(response.getBody, value)

  @Test def testUnknownPathEchoesAHostileValueAsText(): Unit =
    for value <- All.filter(_.nonEmpty) do
      val path = s"/unknown/$value"
      val response = call(request(path))
      Assertions.assertEquals(404, response.getStatusCode, shown(value))
      assertSafeJson(response.getBody, value)
      val error = parse(response.getBody).toTry.success.value.hcursor.downField("error")
      Assertions.assertTrue(error.as[String].exists(_.contains(value)), shown(value))
