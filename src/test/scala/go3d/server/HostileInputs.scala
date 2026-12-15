package go3d.server

import io.circe.Json
import io.circe.parser.parse
import org.junit.jupiter.api.Assertions

import java.net.URLEncoder
import java.nio.charset.StandardCharsets

/** Hostile values for the inputs of both servers (issue #99): the path segments, the `komi` query
  * and the `Authentication` header. Each one tries to break out of a JSON string, to add a key to
  * a JSON document, to smuggle in a header or a script, to climb out of a directory or to be too
  * long to handle.
  */
object HostileInputs:

  /** The key that the injecting values try to add to a JSON document. */
  val InjectedKey: String = "injected"

  private val Quote = "\""
  private val LongValueLength = 10000

  /** The values as a server sees them once it has decoded the request. */
  val Raw: List[String] = List(
    "",
    Quote,
    "\\",
    "\u0000",
    "'",
    s"{$Quote$InjectedKey$Quote:1}",
    s"$Quote,$Quote$InjectedKey$Quote:$Quote",
    s"$Quote},$Quote$InjectedKey$Quote:{$Quote",
    s"\\$Quote,$Quote$InjectedKey$Quote:1,$Quote",
    "</script><script>alert(1)</script>",
    "\r\nX-Injected: 1",
    "../../../etc/passwd",
    "A" * LongValueLength
  )

  /** Texts that are percent-encoded already: a server must not decode them a second time, nor fail
    * on a malformed escape.
    */
  val PercentEncoded: List[String] =
    Raw.filter(_.nonEmpty).map(percentEncoded) ++ List("%", "%zz", "%2F", "%252F")

  /** Every hostile value. */
  val All: List[String] = Raw ++ PercentEncoded

  /** Numbers, or almost numbers, that are no board size or coordinate, nor an `Int` at all. */
  val BadNumbers: List[String] =
    List("0", "-1", "26", "2147483647", "-2147483648", "2147483648", "1e3", "0x1", "1.0", " 1")

  /** The path parameters that are a board size or a coordinate. */
  private val NumberParameters = Set("size", "x", "y", "z")

  /** The hostile values for the path parameter `name`. */
  def valuesFor(name: String): List[String] =
    if NumberParameters.contains(name) then All ++ BadNumbers else All

  /** Texts that a komi must not be, though a number parser might take them. */
  val BadKomis: List[String] =
    List("NaN", "Infinity", "-Infinity", "1e308", "0x1p3", "6.5;", "6.5\u0000", "6,5", "½")

  /** The values of the path parameters of a valid request in the game `gameId`. */
  def validParameters(gameId: String): Map[String, String] =
    RouteContract.ParameterValues ++ Map("gameId" -> gameId, "size" -> "3")

  /** A path of the spec with its `parameter` left open: `path(segment)` puts `segment` there.
    * `statuses` are the statuses the spec documents for it.
    */
  case class OpenPath(parameter: String, statuses: Set[Int], path: String => String):
    /** Asserts that the spec documents `status` for this path, unless no route matched it. */
    def assertDocumented(status: Int, routed: Boolean, context: String): Unit =
      Assertions.assertTrue(!routed || statuses.contains(status), s"$status for $context")

  private val Parameter = """\{(.+)\}""".r

  /** Each path of `docs/openapi.json` that `transport` serves, once for each of its parameters,
    * with that parameter left open and the others from `valid`.
    */
  def openPaths(transport: String, valid: Map[String, String]): List[OpenPath] =
    val spec = OpenApiSpec.load().flatMap(OpenApiSpec.paths).getOrElse(Assertions.fail("no spec"))
    for
      specPath <- spec.filter(_.transports.contains(transport))
      segments = specPath.segments
      case (Parameter(name), index) <- segments.zipWithIndex
    yield OpenPath(name, specPath.statuses, value => render(segments, index, value, valid))

  /** The path of `segments` with `value` at `index` and each other parameter's value from `valid`.
    */
  private def render(
      segments: List[String],
      index: Int,
      value: String,
      valid: Map[String, String]
  ): String =
    segments.zipWithIndex.map {
      case (_, `index`) => value
      case (Parameter(name), _) => valid.getOrElse(name, Assertions.fail(s"no value for $name"))
      case (segment, _) => segment
    }.mkString("/", "/", "")

  /** `value` percent-encoded once, as a path segment or a query value. */
  def percentEncoded(value: String): String =
    URLEncoder.encode(value, StandardCharsets.UTF_8).replace("+", "%20")

  /** The start of `value` for an assertion message: some values are long. */
  def shown(value: String): String = value.take(40)

  /** Every object key of `json`, at any depth. */
  def keys(json: Json): List[String] =
    json.fold(
      List(),
      _ => List(),
      _ => List(),
      _ => List(),
      _.toList.flatMap(keys),
      _.toList.flatMap((key, value) => key :: keys(value))
    )

  /** Asserts that `status` is a client error: a hostile input is never a server error. */
  def assertClientError(status: Int, context: String): Unit =
    Assertions.assertTrue(status >= 400 && status < 500, s"$status for $context")

  /** Asserts that `body` is a JSON document in which `input` is no more than text: it parses, has
    * no injected key and no unescaped control character.
    */
  def assertSafeJson(body: String, input: String): Unit =
    val json = parse(body)
    val context = shown(input)
    Assertions.assertTrue(json.isRight, s"not JSON for $context: ${shown(body)}")
    Assertions.assertFalse(json.exists(keys(_).contains(InjectedKey)), s"injected by $context")
    Assertions.assertFalse(body.exists(_ < ' '), s"unescaped control character for $context")
