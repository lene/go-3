package go3d.server.lambda

import com.amazonaws.services.lambda.runtime.{Context, RequestHandler}
import com.amazonaws.services.lambda.runtime.events.{
  APIGatewayProxyRequestEvent, APIGatewayProxyResponseEvent
}
import com.typesafe.scalalogging.LazyLogging
import go3d.{BadBoardSize, BadColor, Color, GameOver, Goban, GoException, IllegalMove}
import go3d.server.{
  AccessLog, AuthorizationError, AuthorizationMethodWrong, AuthorizationMissing, DuplicateColor,
  GoResponse, IdGenerator, KomiQuery, NonexistentGame, NotReadyToSet, OpenGamesResponse,
  ServerException,
  encodeGoResponse
}
import go3d.server.service.{
  ConcurrentModification, DynamoDBGameStore, GameService, S3GameArchive, UnconfiguredArchive
}
import io.circe.Json
import io.circe.syntax._

import java.net.URLDecoder
import java.nio.charset.StandardCharsets
import java.util.concurrent.atomic.AtomicBoolean
import scala.concurrent.duration.Duration
import scala.jdk.CollectionConverters._
import scala.util.{Failure, Success, Try}

/** The server has no game store configured, so it cannot accept writes. */
class ServiceUnavailable extends ServerException("game store is not configured")

/** AWS Lambda handler for the game API, on top of [[GameService]]. The routes and responses are
  * those of the http4s server (`http4s/GoHttpService.scala`):
  *
  *   GET /health                    → 200 1
  *   GET /openGames                 → OpenGamesResponse: `ids` and `games`, an {id, komi} each
  *   GET /new/{size}[?komi=k]       → GameCreatedResponse; komi 0.5 unless given (see [[Komi]])
  *   GET /register/{gameId}/{color} → PlayerRegisteredResponse with the bearer token
  *   GET /status/{gameId}           → StatusResponse; with a bearer token also moves and `ready`
  *   GET /status/{gameId}/{n}       → StatusResponse of the game after its first n moves
  *   GET /archived/{gameId}         → 302 to a pre-signed S3 URL of the finished game's archive
  *   GET /set/{gameId}/{x}/{y}/{z}  → StatusResponse (bearer token required)
  *   GET /pass/{gameId}             → StatusResponse (bearer token required)
  *
  * The StatusResponse of `/status`, `/status/{n}`, `/set` and `/pass` has `over`, and the `winner`
  * if and only if `over` is true: after the move that ends the game, and in a replay to its end.
  *
  * The token is sent as `Authentication: Bearer <token>`. Errors map to the http4s statuses (see
  * [[LambdaHandler.statusOf]]); a move that lost a race with another request returns 409 and the
  * client should refetch the status.
  *
  * Each invocation logs one [[AccessLog]] line with its `route`, and `coldStart` true at the first
  * invocation in the JVM.
  *
  * @param service None when DynamoDB is not configured: reads then find no games and writes
  *                return 503
  * @param coldStart true until the first invocation, which sets it to false
  */
class LambdaHandler(service: Option[GameService], coldStart: AtomicBoolean)
    extends RequestHandler[APIGatewayProxyRequestEvent, APIGatewayProxyResponseEvent]
    with LazyLogging:

  /** With the cold-start flag of the JVM. */
  def this(service: Option[GameService]) = this(service, LambdaHandler.ColdStart)

  /** Used by the Lambda runtime: DynamoDB and S3 as configured in the environment. */
  def this() = this(LambdaHandler.serviceFromEnv())

  def handleRequest(
      event: APIGatewayProxyRequestEvent,
      context: Context
  ): APIGatewayProxyResponseEvent =
    val start = System.nanoTime()
    val path = Option(event.getPath).getOrElse("/")
    val (route, response) = dispatch(event, path)
    AccessLog.log(
      LambdaHandler.sourceIp(event),
      Option(event.getHttpMethod).getOrElse(""),
      path,
      response.getStatusCode,
      Duration.fromNanos(System.nanoTime() - start).toMillis,
      ("route", route.asJson),
      ("coldStart", coldStart.getAndSet(false).asJson)
    )
    response

  /** The route template (as in the API's route keys) of the request and its response. */
  private def dispatch(
      event: APIGatewayProxyRequestEvent,
      path: String
  ): (String, APIGatewayProxyResponseEvent) =
    val token = bearerToken(event)
    // tuples, not `->`: scoverage does not instrument the arguments of `->`
    segments(path) match
      case List("health") => ("/health", jsonResponse(200, "1"))
      case List("openGames") =>
        val openGames = service.fold[Try[GoResponse]](Success(OpenGamesResponse(List())))(
          _.openGames().map(OpenGamesResponse(_))
        )
        ("/openGames", respond(openGames))
      case List("new", IntSegment(size)) =>
        val created = Goban.checkSize(size)
          .flatMap(_ => KomiQuery.fromValues(komiValues(event), size))
          .flatMap(komi => writeService.flatMap(_.newGame(size, komi)))
        ("/new/{size}", respond(created))
      case List("register", GameIdSegment(gameId), ColorSegment(color)) =>
        ("/register/{gameId}/{color}", respond(writeService.flatMap(_.register(gameId, color))))
      case List("status", GameIdSegment(gameId)) =>
        val status = readService(gameId).flatMap(s => token.flatMap(t => s.status(gameId, t)))
        ("/status/{gameId}", respond(status))
      case List("status", GameIdSegment(gameId), IntSegment(moveCount)) =>
        val replay = readService(gameId).flatMap(_.statusAt(gameId, moveCount))
        ("/status/{gameId}/{moveCount}", respond(replay))
      case List("archived", GameIdSegment(gameId)) =>
        val response = readService(gameId).flatMap(_.archivedUrl(gameId)) match
          case Success(Some(url)) => redirect(url)
          case Success(None) => errorResponse(404, "no archive of game " + gameId)
          case Failure(e) => respond(Failure(e))
        ("/archived/{gameId}", response)
      case List("set", GameIdSegment(gameId), IntSegment(x), IntSegment(y), IntSegment(z)) =>
        val set = requiredToken(token).flatMap(t => writeService.flatMap(_.set(gameId, t, x, y, z)))
        ("/set/{gameId}/{x}/{y}/{z}", respond(set))
      case List("pass", GameIdSegment(gameId)) =>
        val pass = requiredToken(token).flatMap(t => writeService.flatMap(_.pass(gameId, t)))
        ("/pass/{gameId}", respond(pass))
      case _ => (LambdaHandler.UnmatchedRoute, errorResponse(404, "Not found: " + path))

  /** The raw values of the `komi` query parameter; None if the request has none. Payload format
    * 1.0 fills the multi-value map, so it is read first; an event with only the single-value map
    * gets its one value from there.
    */
  private def komiValues(event: APIGatewayProxyRequestEvent): Option[Seq[String]] =
    def komiIn[A](params: java.util.Map[String, A]): Option[A] =
      Option(params).flatMap(p => Option(p.get(KomiQuery.Parameter)))
    komiIn(event.getMultiValueQueryStringParameters).map(_.asScala.toSeq)
      .orElse(komiIn(event.getQueryStringParameters).map(Seq(_)))

  private def writeService: Try[GameService] =
    service.fold[Try[GameService]](Failure(ServiceUnavailable()))(Success(_))

  /** Without a store there are no games, so reading one finds nothing. */
  private def readService(gameId: String): Try[GameService] =
    service.fold[Try[GameService]](Failure(NonexistentGame(gameId, List())))(Success(_))

  /** The bearer token of the request: None without an `Authentication` header, a failure when the
    * header is not `Bearer <token>`.
    */
  private def bearerToken(event: APIGatewayProxyRequestEvent): Try[Option[String]] =
    val headers = Option(event.getHeaders).fold(Map.empty[String, String])(_.asScala.toMap)
    headers.collectFirst { case (name, value) if name.equalsIgnoreCase("Authentication") => value }
      .fold[Try[Option[String]]](Success(None)) { value =>
        value.trim.split("\\s+").toList match
          case List(method, token) if method.equalsIgnoreCase("Bearer") => Success(Some(token))
          case parts => Failure(AuthorizationMethodWrong(parts.headOption.getOrElse("")))
      }

  private def requiredToken(token: Try[Option[String]]): Try[String] =
    token.flatMap(_.fold[Try[String]](Failure(AuthorizationMissing(Map())))(Success(_)))

  private def respond(result: Try[GoResponse]): APIGatewayProxyResponseEvent =
    result match
      case Success(response) => jsonResponse(200, response.asJson.noSpaces)
      case Failure(e) =>
        val status = LambdaHandler.statusOf(e)
        if status >= 500 then logger.error("request failed", e)
        // authorization failures and unexpected errors do not echo details back to the client
        val message = e match
          case _: AuthorizationError => "unauthorized"
          case _: ServerException | _: GoException | _: NoSuchElementException =>
            e.getClass.getSimpleName + ": " + e.getMessage
          case _ => "internal error"
        errorResponse(status, message)

  private def errorResponse(statusCode: Int, message: String): APIGatewayProxyResponseEvent =
    jsonResponse(statusCode, Json.obj("error" -> Json.fromString(message)).noSpaces)

  private def redirect(url: String): APIGatewayProxyResponseEvent =
    val resp = new APIGatewayProxyResponseEvent()
    resp.setStatusCode(302)
    resp.setBody("")
    resp.setHeaders(Map("Location" -> url, LambdaHandler.NoSniff).asJava)
    resp

  private def jsonResponse(statusCode: Int, body: String): APIGatewayProxyResponseEvent =
    val resp = new APIGatewayProxyResponseEvent()
    resp.setStatusCode(statusCode)
    resp.setBody(body)
    resp.setHeaders(Map("Content-Type" -> "application/json", LambdaHandler.NoSniff).asJava)
    resp

  /** The URL-decoded path segments; none for a malformed path, which then matches no route. */
  private def segments(path: String): List[String] =
    Try(path.split('/').toList.filter(_.nonEmpty).map(URLDecoder.decode(_, StandardCharsets.UTF_8)))
      .getOrElse(List())

  private object IntSegment:
    def unapply(segment: String): Option[Int] = segment.toIntOption

  private object GameIdSegment:
    def unapply(segment: String): Option[String] = Some(segment).filter(IdGenerator.isValidId)

  private object ColorSegment:
    def unapply(segment: String): Option[Color] = segment.headOption.flatMap(Color(_).toOption)

object LambdaHandler:
  /** The `route` of the access line of a request that matches no route. */
  val UnmatchedRoute = "unmatched"

  /** The header of every response that keeps a browser from guessing another content type. */
  private val NoSniff = "X-Content-Type-Options" -> "nosniff"

  /** Whether no handler in this JVM has been invoked yet. */
  private val ColdStart = AtomicBoolean(true)

  /** The client IP of the request: `requestContext.identity.sourceIp`, which API Gateway takes from
    * the connection, so that unlike `X-Forwarded-For` the client cannot set it.
    */
  def sourceIp(event: APIGatewayProxyRequestEvent): String =
    Option(event.getRequestContext).flatMap(context => Option(context.getIdentity))
      .flatMap(identity => Option(identity.getSourceIp))
      .getOrElse(AccessLog.UnknownIp)

  /** The service on the DynamoDB tables and S3 bucket in the environment, if DynamoDB is set up. */
  def serviceFromEnv(): Option[GameService] =
    DynamoDBGameStore.fromEnv().map(store =>
      GameService(store, S3GameArchive.fromEnv().getOrElse(UnconfiguredArchive))
    )

  /** The HTTP status for a failed request, as the http4s server's `BaseHandler` maps it. */
  def statusOf(e: Throwable): Int =
    e match
      case _: BadBoardSize | _: BadColor | _: DuplicateColor | _: NotReadyToSet => 400
      case _: NoSuchElementException | _: NonexistentGame => 404
      case _: AuthorizationError => 401
      case _: ConcurrentModification => 409
      case _: ServiceUnavailable => 503
      case _: ServerException => 500
      case _: IllegalMove => 400
      case _: GameOver => 410
      case _ => 500
