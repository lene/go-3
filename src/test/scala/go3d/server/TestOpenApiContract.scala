package go3d.server

import cats.effect.IO
import cats.effect.unsafe.implicits.global
import cats.syntax.traverse.*
import ch.qos.logback.classic.{Level, Logger}
import com.amazonaws.services.lambda.runtime.events.APIGatewayProxyRequestEvent
import go3d.server.http4s.Http4sApp
import go3d.server.lambda.LambdaHandler
import go3d.server.service.{GameService, InMemoryGameArchive, InMemoryGameStore}
import io.circe.{ACursor, Json}
import io.circe.parser.parse
import org.http4s.{Method, Request, Status, Uri}
import org.scalatest.BeforeAndAfterAll
import org.scalatest.EitherValues.*
import org.scalatest.funsuite.AnyFunSuite
import org.slf4j.LoggerFactory

import java.nio.file.{Files, Path, Paths}
import scala.util.Try

/** A path of the OpenAPI spec: the transports that route it and the statuses it documents. */
case class SpecPath(template: String, transports: Set[String], statuses: Set[Int]):
  def segments: List[String] = template.split('/').toList.filter(_.nonEmpty)

/** Reads `docs/openapi.json`, and changes it in memory for the tests that show the check works. */
object OpenApiSpec:
  val File: Path = Paths.get("docs", "openapi.json")
  val Transports: Set[String] = Set(Http4sRouter.Name, LambdaRouter.Name)

  def load(): Either[String, Json] =
    Try(Files.readString(File)).toEither.left.map(_.getMessage)
      .flatMap(text => parse(text).left.map(_.getMessage))

  def paths(spec: Json): Either[String, List[SpecPath]] =
    val items = spec.hcursor.downField("paths")
    items.keys.toList.flatten.traverse(template => specPath(items.downField(template), template))

  private def specPath(item: ACursor, template: String): Either[String, SpecPath] =
    for
      transports <- item.downField("x-transports").as[Set[String]].left.map(e =>
        s"$template: x-transports: ${e.getMessage}"
      )
      _ <- Either.cond(transports.subsetOf(Transports), (), s"$template: unknown transport")
      responses = item.downField("get").downField("responses").keys.toList.flatten
    yield SpecPath(template, transports, responses.flatMap(_.toIntOption).toSet)

  def withoutPath(spec: Json, template: String): Json =
    spec.hcursor.downField("paths").downField(template).delete.top.getOrElse(spec)

  /** `spec` with the path item of `template` added, or replaced, by one without operations. */
  def withPath(spec: Json, template: String, transports: Set[String]): Json =
    val item = Json.obj("x-transports" -> Json.fromValues(transports.map(Json.fromString)))
    spec.hcursor.downField("paths").withFocus(_.mapObject(_.add(template, item))).top
      .getOrElse(spec)

/** A transport's router: the status it answers a GET of `path` with, None if no route matched. */
trait Router:
  def name: String
  def route(path: String): Option[Int]

/** The http4s server; `orNotFound` answers a path that no route matches with this body. */
object Http4sRouter extends Router:
  val Name = "http4s"
  private val NotRoutedBody = "Not found"
  private val app = Http4sApp()

  def name: String = Name
  def route(path: String): Option[Int] =
    val response = app.run(Request[IO](Method.GET, Uri.unsafeFromString(path))).unsafeRunSync()
    val body = response.bodyText.compile.string.unsafeRunSync()
    Option.unless(response.status == Status.NotFound && body == NotRoutedBody)(
      response.status.code
    )

/** The Lambda handler on an in-memory store, invoked as `TestLambdaHandler` does. */
object LambdaRouter extends Router:
  val Name = "lambda"
  private val handler =
    new LambdaHandler(Some(GameService(InMemoryGameStore(), InMemoryGameArchive(false))))

  def name: String = Name

  // LambdaHandler does not use the Context, which the AWS Lambda API allows to be null
  @SuppressWarnings(Array("org.wartremover.warts.Null"))
  def route(path: String): Option[Int] =
    val event = new APIGatewayProxyRequestEvent().withPath(path).withHttpMethod("GET")
    val response = handler.handleRequest(event, null)
    val notRouted = Json.obj("error" -> Json.fromString(s"Not found: $path"))
    val status = response.getStatusCode.intValue
    Option.unless(status == 404 && parse(response.getBody) == Right(notRouted))(status)

/** The paths of a spec that a router does not route, and the paths it routes beyond the spec. */
case class RouteMismatch(notRouted: Set[String], notInSpec: Set[String])

/** Compares a router with the spec. The route tables are pattern matches, which cannot be listed,
  * so the comparison sends a request for every path of up to one segment more than the longest
  * spec path: its first segment one the spec starts a path with or one it does not have, each other
  * segment a parameter value or a literal from the spec. A route that needs a literal segment the
  * spec does not have (except a first one) is not found this way.
  */
object RouteContract:
  /** A game id that no suite creates: the probes find no game with it. */
  val GameId = "SPEC42"

  /** The value of each path parameter in a request: no value matches the pattern of another. */
  val ParameterValues: Map[String, String] = Map(
    "gameId" -> GameId,
    "color" -> "@",
    "size" -> "1",
    "moveCount" -> "1",
    "x" -> "1",
    "y" -> "1",
    "z" -> "1"
  )
  val UnknownSegment = "unknown"
  private val Parameter = """\{(.+)\}""".r

  def concretePath(path: SpecPath): Either[String, String] = concreteSegments(path).map(render)

  private def concreteSegments(path: SpecPath): Either[String, List[String]] =
    path.segments.traverse {
      case Parameter(name) => ParameterValues.get(name).toRight(s"no value for parameter $name")
      case literal => Right(literal)
    }

  private def render(segments: List[String]): String = segments.mkString("/", "/", "")

  /** The paths a request is sent for. */
  def probes(spec: List[SpecPath]): Either[String, List[String]] =
    spec.traverse(concreteSegments).map { paths =>
      val first = (paths.flatMap(_.headOption) :+ UnknownSegment).distinct
      val rest = (ParameterValues.values.toList ++ paths.flatMap(_.drop(1))).distinct
      val longest = paths.map(_.length).maxOption.getOrElse(0) + 1
      val tails = (1 until longest).scanLeft(List(List[String]())) { (shorter, _) =>
        shorter.flatMap(tail => rest.map(tail :+ _))
      }.flatten
      for head <- first; tail <- tails yield render(head :: tail)
    }

  def mismatch(spec: List[SpecPath], router: Router): Either[String, RouteMismatch] =
    for
      probed <- probes(spec)
      expected <- served(spec, router.name)
    yield
      val routed = probed.filter(router.route(_).isDefined).toSet
      RouteMismatch(expected -- routed, routed -- expected)

  def served(spec: List[SpecPath], transport: String): Either[String, Set[String]] =
    spec.filter(_.transports.contains(transport)).traverse(concretePath).map(_.toSet)

class TestOpenApiContract extends AnyFunSuite with BeforeAndAfterAll:
  import RouteContract.GameId

  private val Routers = List(Http4sRouter, LambdaRouter)
  private lazy val specJson = OpenApiSpec.load().value
  private lazy val spec = OpenApiSpec.paths(specJson).value

  override def beforeAll(): Unit = RateLimiter.reset()

  /** The http4s server keeps its state in global objects: leave none of the probes' behind. */
  override def afterAll(): Unit =
    RateLimiter.reset()
    Players.unregister(GameId)
    Tokens.unregisterGame(GameId)

  /** Lambda logs a line per request: keep the probes out of the build log. A logger that is not
    * logback's yet (SLF4J still initialising) stays as it is, which only makes the log longer.
    */
  private def quietly[T](action: => T): T =
    LoggerFactory.getLogger(classOf[LambdaHandler]) match
      case logger: Logger =>
        val previous = logger.getLevel
        logger.setLevel(Level.WARN)
        try action
        finally logger.setLevel(previous)
      case _ => action

  private def mismatch(specPaths: List[SpecPath], router: Router): RouteMismatch =
    quietly(RouteContract.mismatch(specPaths, router)).value

  test("the spec lists the transports of every path"):
    assert(spec.nonEmpty)
    assert(spec.forall(_.transports.nonEmpty))

  test("a path no route matches gets the router's not-found answer on both transports"):
    val unknown = "/" + RouteContract.UnknownSegment
    for router <- Routers do assert(quietly(router.route(unknown)).isEmpty, router.name)

  for router <- Routers do
    test(s"${router.name} routes exactly the spec's paths of its transport"):
      assert(mismatch(spec, router) == RouteMismatch(Set(), Set()))

    test(s"${router.name} answers every spec path with a documented status"):
      for path <- spec.filter(_.transports.contains(router.name)) do
        val concrete = RouteContract.concretePath(path).value
        val status = quietly(router.route(concrete))
        assert(status.exists(path.statuses.contains), s"$concrete: $status")

  test("the comparison reports a routed path that the spec leaves out"):
    val removed = "/pass/{gameId}/d"
    val specPaths = OpenApiSpec.paths(OpenApiSpec.withoutPath(specJson, removed)).value
    assert(specPaths.length == spec.length - 1)
    assert(mismatch(specPaths, Http4sRouter) == RouteMismatch(Set(), Set(s"/pass/$GameId/d")))

  test("the comparison reports a spec path that the router does not route"):
    val added = OpenApiSpec.withPath(specJson, "/resign/{gameId}", OpenApiSpec.Transports)
    val specPaths = OpenApiSpec.paths(added).value
    for router <- Routers do
      assert(mismatch(specPaths, router) == RouteMismatch(Set(s"/resign/$GameId"), Set()))

  test("the comparison reports a path the spec gives a transport that does not route it"):
    val widened = OpenApiSpec.withPath(specJson, "/status/{gameId}/d", OpenApiSpec.Transports)
    val specPaths = OpenApiSpec.paths(widened).value
    assert(mismatch(specPaths, LambdaRouter) == RouteMismatch(Set(s"/status/$GameId/d"), Set()))
