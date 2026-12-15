package go3d.client

import go3d._
import org.junit.jupiter.api.{Assertions, Test}
import org.scalatest.TryValues.*
import org.rogach.scallop.exceptions.ValidationFailure
import java.net.UnknownHostException
import scala.util.Try

val ClientTestPort = 64556

// command line options used by the client tests
val ServerOpt = "--server"
val PortOpt = "--port"
val UrlOpt = "--url"
val GameIdOpt = "--game-id"
val TokenOpt = "--token"
val SizeOpt = "--size"
val ColorOpt = "--color"

/** A game id of the form the server gives out, for the tests that need no game behind it. */
val ValidGameId = "ABCDEF"

/** A bearer token of the form the server gives out, which the log lines must not show in full. */
val TestToken = "abcdEFGHIJ"

/** A client of the player of [[TestToken]] in game [[ValidGameId]], for the lines it is shown in. */
def tokenClient(serverURL: String): BaseClient =
  BaseClient(serverURL, ValidGameId, Some(TestToken), None)

/// Asserts that parsing `args` with `parse` fails with an exception of type `expected`.
def assertParseFails[E <: Throwable](
    expected: Class[E],
    parse: Array[String] => Try[BaseClient],
    args: String*
): Unit =
  Assertions.assertInstanceOf(expected, parse(args.toArray).failure.exception)

private val LocalUrl = "http://localhost:" + ClientTestPort.toString

class TestAsciiClient:

  /** The player needs the token to reconnect after a dropped connection (README.md). */
  @Test def testStatusLineShowsTheWholeToken(): Unit =
    val line = AsciiClient.statusLine(tokenClient(LocalUrl))
    Assertions.assertEquals(s"server: $LocalUrl game: $ValidGameId token: $TestToken", line)

  @Test def testReconnectCommandReconnectsThePlayer(): Unit =
    val command = AsciiClient.reconnectCommand(tokenClient(LocalUrl))
    val expected = s"--url $LocalUrl --game-id $ValidGameId --token $TestToken"
    Assertions.assertEquals(s"$$ sbt \"runMain go3d.client.AsciiClient $expected\"", command)

  @Test def testReconnectOptionsConnectToTheSameGameAsTheSamePlayer(): Unit =
    val client = tokenClient(LocalUrl)
    val reconnected = AsciiClient.parseArgs(AsciiClient.reconnectOptions(client).toArray)
    Assertions.assertEquals(
      (client.serverURL, client.id, client.token),
      reconnected.map(c => (c.serverURL, c.id, c.token)).success.value
    )

  @Test def testReconnectCommandOfAWatcherHasNoToken(): Unit =
    val command = AsciiClient.reconnectCommand(BaseClient(LocalUrl, ValidGameId, None, None))
    Assertions.assertTrue(command.endsWith(s"--game-id $ValidGameId\""), command)

  @Test def testUrlReplacesServerAndPort(): Unit =
    val client = AsciiClient.parseArgs(Array(UrlOpt, LocalUrl + "/", GameIdOpt, ValidGameId))
    Assertions.assertEquals(LocalUrl, client.success.value.serverURL)

  @Test def testMalformedGameIdFails(): Unit =
    for id <- List("<id>", "", "ABCDE", "ABCDEFG", "ABC-EF") do
      assertParseFails(
        classOf[ValidationFailure],
        AsciiClient.parseArgs,
        UrlOpt,
        LocalUrl,
        GameIdOpt,
        id
      )

  @Test def testMalformedGameIdWithTokenFailsBeforeAnyRequest(): Unit =
    assertParseFails(
      classOf[ValidationFailure],
      AsciiClient.parseArgs,
      UrlOpt,
      LocalUrl,
      GameIdOpt,
      "<id>",
      TokenOpt,
      "token"
    )

  @Test def testUrlWithServerFails(): Unit =
    assertParseFails(
      classOf[ValidationFailure],
      AsciiClient.parseArgs,
      UrlOpt,
      LocalUrl,
      ServerOpt,
      "localhost",
      GameIdOpt,
      ValidGameId
    )

  @Test def testUrlWithPortFails(): Unit =
    assertParseFails(
      classOf[ValidationFailure],
      AsciiClient.parseArgs,
      UrlOpt,
      LocalUrl,
      PortOpt,
      ClientTestPort.toString,
      GameIdOpt,
      ValidGameId
    )

  @Test def testUrlWithUnsupportedSchemeFails(): Unit =
    assertParseFails(
      classOf[IllegalArgumentException],
      AsciiClient.parseArgs,
      UrlOpt,
      "ftp://localhost",
      GameIdOpt,
      ValidGameId
    )

  @Test def testBadColor(): Unit =
    assertParseFails(
      classOf[BadColor],
      AsciiClient.parseArgs,
      ServerOpt,
      "localhost",
      PortOpt,
      ClientTestPort.toString,
      SizeOpt,
      "3",
      ColorOpt,
      "bx"
    )

  @Test def testUnknownHost(): Unit =
    assertParseFails(
      classOf[UnknownHostException],
      AsciiClient.parseArgs,
      ServerOpt,
      "doesnt-exist",
      PortOpt,
      ClientTestPort.toString,
      SizeOpt,
      "3",
      ColorOpt,
      "b"
    )

  @Test def testMissingServer(): Unit =
    assertParseFails(
      classOf[NoSuchElementException],
      AsciiClient.parseArgs,
      PortOpt,
      ClientTestPort.toString,
      SizeOpt,
      "3",
      ColorOpt,
      "b"
    )

  @Test def testMissingPort(): Unit =
    assertParseFails(
      classOf[NoSuchElementException],
      AsciiClient.parseArgs,
      ServerOpt,
      "localhost",
      SizeOpt,
      "3",
      ColorOpt,
      "b"
    )

  @Test def testMissingColor(): Unit =
    assertParseFails(
      classOf[ValidationFailure],
      AsciiClient.parseArgs,
      ServerOpt,
      "localhost",
      PortOpt,
      ClientTestPort.toString
    )

  @Test def testMissingSize(): Unit =
    assertParseFails(
      classOf[ValidationFailure],
      AsciiClient.parseArgs,
      ServerOpt,
      "localhost",
      PortOpt,
      ClientTestPort.toString,
      ColorOpt,
      "b"
    )

  @Test def testConflictingArguments(): Unit =
    assertParseFails(
      classOf[ValidationFailure],
      AsciiClient.parseArgs,
      ServerOpt,
      "localhost",
      PortOpt,
      ClientTestPort.toString,
      SizeOpt,
      "3",
      GameIdOpt,
      ValidGameId
    )
