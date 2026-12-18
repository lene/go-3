package go3d.server

import io.circe.parser._
import org.junit.jupiter.api.{AfterAll, Assertions, BeforeAll, BeforeEach, Test}
import requests.RequestFailedException
import org.http4s.Status

import java.io.IOException
import java.nio.file.Files
import scala.annotation.tailrec
import scala.concurrent.ExecutionContext.global
import scala.concurrent.duration.DurationInt
import scala.concurrent.{Await, Future}
import scala.io.Source
import scala.util.{Failure, Random, Success, Try}

import go3d._
import go3d.server.http4s.GoHttpService
import org.scalatest.TryValues.*
import org.scalatest.OptionValues.*

val TestPort = 64555
// games and board size of the overlapping last moves: before saves were serialized, about one in
// ten 7x7x7 games ended broken, and each of three runs of 30 games had some
val OverlappingGames = 30
val OverlappingSize = 7
private val Timeout = 1.minute

object TestServer:

  import ch.qos.logback.classic.{Level, Logger}
  import org.slf4j.LoggerFactory

  @BeforeAll def quietLogging(): Unit =
    val root = org.slf4j.Logger.ROOT_LOGGER_NAME
    LoggerFactory.getLogger(root) match
      case l: Logger => l.setLevel(Level.WARN)
      case _ => ()

  // the release of the server, which starts when startHttp4s first reads it
  private lazy val shutdown: Option[cats.effect.IO[Unit]] =
    import cats.effect.unsafe.implicits.global
    val server = GoHttpService(TestPort).server
    Try(server.allocated.unsafeRunSync()._2).toOption

  @BeforeAll def startHttp4s(): Unit =
    val _ = shutdown

  @AfterAll def stopHttp4s(): Unit =
    import cats.effect.unsafe.implicits.global
    shutdown.foreach(_.unsafeRunSync())

class TestServer:

  private def fileIO = Games.fileIO.getOrElse(
    sys.error("Games not initialized - check test setup")
  )

  @BeforeEach def resetRateLimiter(): Unit = RateLimiter.reset()

  @BeforeEach def setupTempDir(): Unit =
    val dir = Files.createTempDirectory("go3d").toString
    Games.init(dir)

  @Test def testNewGame(): Unit =
    val response = GameData.create(TestSize)
    Assertions.assertNotNull(response.id)
    Assertions.assertNotEquals("", response.id)
    Assertions.assertEquals(TestSize, response.size)

  @Test def testNewGameFailsWithBadSize(): Unit =
    Assertions.assertThrows(
      classOf[IOException],
      () => getJson(s"http://localhost:$TestPort/new/1")
    )
    Assertions.assertThrows(
      classOf[IOException],
      () => getJson(s"http://localhost:$TestPort/new/4")
    )
    Assertions.assertThrows(
      classOf[IOException],
      () => getJson(s"http://localhost:$TestPort/new/27")
    )

  @Test def testNewGameWithBadSizeSetsStatus400(): Unit =
    assertFailsWithStatus(
      s"http://localhost:$TestPort/new/27",
      Status.BadRequest.code
    )

  private def komiOfNewGame(query: String): Double =
    val created = getGCR(s"${GameData.ServerURL}/new/$TestSize$query")
    getSR(s"${GameData.ServerURL}/status/${created.id}", Map()).game.komi

  @Test def testNewGameHasDefaultKomi(): Unit =
    Assertions.assertEquals(0.5, komiOfNewGame(""))

  @Test def testNewGameWithKomiHasThatKomi(): Unit =
    Assertions.assertEquals(6.5, komiOfNewGame("?komi=6.5"))
    Assertions.assertEquals(-0.5, komiOfNewGame("?komi=-0.5"))

  @Test def testNewGameWithBadKomiSetsStatus400(): Unit =
    val queries = BadKomiTexts.map(text => s"?komi=$text") ++ List("?komi", "?komi=6.5&komi=6.5")
    for query <- queries do
      RateLimiter.reset()
      assertFailsWithStatus(
        s"${GameData.ServerURL}/new/$TestSize$query",
        Status.BadRequest.code
      )

  @Test def testRegisterOnePlayer(): Unit =
    val newGameResponse = GameData.create(TestSize)
    val registerResponse = GameData.register(newGameResponse.id, Black)
    Assertions.assertEquals(TestSize, registerResponse.game.size)
    Assertions.assertEquals(Black, registerResponse.color)

  @Test def testRegisterBadColorSetsStatus404(): Unit =
    val newGameResponse = GameData.create(TestSize)
    assertFailsWithStatus(
      s"${GameData.ServerURL}/register/${newGameResponse.id}/X",
      Status.NotFound.code
    )

  @Test def testRegisterTwoPlayers(): Unit =
    val newGameResponse = GameData.create(TestSize)
    GameData.register(newGameResponse.id, Black)
    val registerResponse = GameData.register(newGameResponse.id, White)
    Assertions.assertEquals(TestSize, registerResponse.game.size)
    Assertions.assertEquals(White, registerResponse.color)

  @Test def testRegisterTwoPlayersBlackLastSetsReady(): Unit =
    val newGameResponse = GameData.create(TestSize)
    GameData.register(newGameResponse.id, White)
    val registerResponse = GameData.register(newGameResponse.id, Black)
    Assertions.assertTrue(registerResponse.ready)

  @Test def testRegisterTwoPlayersWhiteLastDoesNotSetReady(): Unit =
    val newGameResponse = GameData.create(TestSize)
    GameData.register(newGameResponse.id, Black)
    val registerResponse = GameData.register(newGameResponse.id, White)
    Assertions.assertFalse(registerResponse.ready)

  @Test def testRegisterOnlyBlackDoesNotSetReady(): Unit =
    val newGameResponse = GameData.create(TestSize)
    val registerResponse = GameData.register(newGameResponse.id, Black)
    Assertions.assertFalse(registerResponse.ready)

  @Test def testRegisterOnlyWhiteDoesNotSetReady(): Unit =
    val newGameResponse = GameData.create(TestSize)
    val registerResponse = GameData.register(newGameResponse.id, White)
    Assertions.assertFalse(registerResponse.ready)

  @Test def testRegisterOnlyBlackDoesNotReturnReadyStatus(): Unit =
    val newGameResponse = GameData.create(TestSize)
    val registerResponse = GameData.register(newGameResponse.id, Black)
    val statusResponse = getSR(
      s"${GameData.ServerURL}/status/${newGameResponse.id}",
      Map("Authentication" -> s"Bearer ${registerResponse.authToken}")
    )
    Assertions.assertFalse(statusResponse.ready)

  @Test def testRegisterOnlyWhiteDoesNotReturnReadyStatus(): Unit =
    val newGameResponse = GameData.create(TestSize)
    val registerResponse = GameData.register(newGameResponse.id, White)
    val statusResponse = getSR(
      s"${GameData.ServerURL}/status/${newGameResponse.id}",
      Map("Authentication" -> s"Bearer ${registerResponse.authToken}")
    )
    Assertions.assertFalse(statusResponse.ready)

  @Test def testRegisterSamePlayerTwiceFails(): Unit =
    val newGameResponse = GameData.create(TestSize)
    GameData.register(newGameResponse.id, Black)
    Assertions.assertThrows(
      classOf[IOException],
      () => GameData.register(newGameResponse.id, Black)
    )

  @Test def testRegisterAtNonexistentGameFails(): Unit =
    val newGameResponse = GameData.create(TestSize)
    Assertions.assertThrows(
      classOf[IOException],
      () => GameData.register(newGameResponse.id + "NOPE!", Black)
    )

  @Test def testGetStatusAfterBothRegisteredForBlackIsReady(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = gameData.status(Black)
    Assertions.assertTrue(statusResponse.ready)

  @Test def testGetStatusAfterBothRegisteredForWhiteIsNotReady(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = gameData.status(White)
    Assertions.assertFalse(statusResponse.ready, statusResponse.toString)

  @Test def testGetStatusAfterBothRegisteredForBlackHasPossibleMoves(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = gameData.status(Black)
    Assertions.assertTrue(statusResponse.moves.nonEmpty)

  @Test def testGetStatusAfterBothRegisteredForWhiteHasNoPossibleMoves(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = gameData.status(White)
    Assertions.assertTrue(statusResponse.moves.isEmpty, statusResponse.moves.toString)

  @Test def testSetStoneWithoutAuthFails(): Unit =
    val gameData = setUpGame(TestSize)
    Assertions.assertThrows(
      classOf[RequestFailedException],
      () => getSR(s"http://localhost:$TestPort/set/${gameData.id}/1/1/1", Map())
    )

  @Test def testSetStoneWithoutAuthSetsStatus401(): Unit =
    val gameData = setUpGame(TestSize)
    assertFailsWithStatus(s"http://localhost:$TestPort/set/${gameData.id}/1/1/1", 401)

  @Test def testPassWithoutAuthSetsStatus401(): Unit =
    val gameData = setUpGame(TestSize)
    assertFailsWithStatus(s"http://localhost:$TestPort/pass/${gameData.id}", 401)

  @Test def testSetStoneForBlackAtReadyStatusSucceeds(): Unit = gameWithBlackAt111(TestSize)

  @Test def testSetStoneForBlackAtReadyStatusReturnsUpdatedBoard(): Unit =
    val setResponse = gameWithBlackAt111(TestSize)
    Assertions.assertEquals(Black, setResponse.game.at(1, 1, 1))

  @Test def testSetStoneForBlackAtReadyStatusReturnsStatusNotReady(): Unit =
    val setResponse = gameWithBlackAt111(TestSize)
    Assertions.assertFalse(setResponse.ready)

  @Test def testSetStoneForBlackAtReadyStatusReturnsNoPossibleMoves(): Unit =
    val setResponse = gameWithBlackAt111(TestSize)
    Assertions.assertTrue(setResponse.moves.isEmpty)

  @Test def testSetStoneWhenNotReadyFails(): Unit =
    val gameData = setUpGame(TestSize)
    Assertions.assertFalse(gameData.status(White).ready)
    Assertions.assertThrows(
      classOf[RequestFailedException],
      () => gameData.set(White, 1, 1, 1)
    )

  @Test def testSetStoneWhenNotReadySetsStatus400(): Unit =
    val gameData = setUpGame(TestSize)
    assertFailsWithStatus(
      s"http://localhost:$TestPort/set/${gameData.id}/1/1/1",
      Status.BadRequest.code,
      Map("Authentication" -> s"Bearer ${gameData.token(White)}")
    )

  @Test def testPassWhenNotReadyFails(): Unit =
    val gameData = setUpGame(TestSize)
    Assertions.assertFalse(gameData.status(White).ready)
    Assertions.assertThrows(classOf[RequestFailedException], () => gameData.pass(White))

  @Test def testPassWhenNotReadySetsStatus400(): Unit =
    val gameData = setUpGame(TestSize)
    assertFailsWithStatus(
      s"http://localhost:$TestPort/pass/${gameData.id}",
      Status.BadRequest.code,
      Map("Authentication" -> s"Bearer ${gameData.token(White)}")
    )

  @Test def testGetStatusForBlackAfterBlackSetStoneReturnsStatusNotReady(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = gameData.status(Black)
    val pos = statusResponse.moves.last
    gameData.set(Move(pos, Black))
    val statusResponseAgain = gameData.status(Black)
    Assertions.assertFalse(statusResponseAgain.ready)

  @Test def testGetStatusForBlackAfterBlackSetStoneReturnsStatusNoPossibleMoves(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = gameData.status(Black)
    val pos = statusResponse.moves.last
    gameData.set(Move(pos, Black))
    val statusResponseAgain = gameData.status(Black)
    Assertions.assertTrue(statusResponseAgain.moves.isEmpty)

  @Test def testGetStatusForWhiteAfterBlackSetStoneReturnsReady(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = gameData.status(Black)
    val pos = statusResponse.moves.last
    gameData.set(Move(pos, Black))
    val statusResponseAgain = gameData.status(White)
    Assertions.assertTrue(statusResponseAgain.ready)

  @Test def testGetStatusForWhiteAfterBlackSetStoneReturnsUpdatedBoard(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = gameData.status(Black)
    val pos = statusResponse.moves.last
    gameData.set(Move(pos, Black))
    val statusResponseAgain = gameData.status(White)
    Assertions.assertEquals(Black, statusResponseAgain.game.at(pos))

  @Test def testGetStatusForWhiteAfterBlackSetStoneReturnsPossibleMoves(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = gameData.status(Black)
    val pos = statusResponse.moves.last
    gameData.set(Move(pos, Black))
    val statusResponseAgain = gameData.status(White)
    Assertions.assertTrue(statusResponseAgain.moves.nonEmpty)

  @Test def testGetStatusWithoutAuthReturnsBoardButNothingElse(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = gameData.status()
    Assertions.assertFalse(statusResponse.ready)
    gameData.set(Black, 1, 1, 1)
    val statusResponseAgain = gameData.status()
    Assertions.assertFalse(statusResponseAgain.ready)
    Assertions.assertEquals(0, statusResponseAgain.moves.length)
    Assertions.assertEquals(Black, statusResponseAgain.game.at(1, 1, 1))

  @Test def testPassReturnsNonReadyStatus(): Unit =
    val gameData = setUpGame(TestSize)
    val passResponse = gameData.pass(Black)
    Assertions.assertFalse(passResponse.ready)
    Assertions.assertTrue(passResponse.moves.isEmpty)

  @Test def testPassTwiceReturnsGameOver(): Unit =
    val gameData = setUpGame(TestSize)
    gameData.pass(Black)
    val pass2Response = gameData.pass(White)
    Assertions.assertTrue(pass2Response.game.isOver)

  @Test def testPlayListOfMoves(): Unit =
    val gameData = setUpGame(TestSize)
    playListOfMoves(gameData, CaptureMoves.dropRight(1))
    val game = gameData.status().game
    for move <- CaptureMoves.dropRight(1) do
      Assertions.assertEquals(
        move.color,
        game.at(move.position),
        move.toString + "\n" + game.toString
      )

  @Test def testCaptureStone(): Unit =
    val gameData = setUpGame(TestSize)
    playListOfMoves(gameData, CaptureMoves)
    val game = gameData.status().game
    Assertions.assertEquals(Empty, game.at(Position(2, 2, 1)), "\n" + game.toString)

  @Test def testCaptureTwoDisjointStonesWithOneMove(): Unit =
    val gameData = setUpGame(5)
    val statusResponse = playListOfMoves(gameData, TwoDisjointStonesCaptureSetup)
    Assertions.assertTrue(statusResponse.game.captures.isEmpty)
    val statusResponseAgain = playListOfMoves(gameData, List(Move(3, 1, 1, White)))
    Assertions.assertEquals(2, statusResponseAgain.game.captures(White))

  @Test def testPlayRandomGame(): Unit =
    val gameData = setUpGame(TestSize)
    gameData.playRandomGame(true)

  @Test def testPlayRandomGameIsSaved(): Unit =
    val gameData = setUpGame(TestSize)
    gameData.playRandomGame(false)
    Assertions.assertTrue(
      IOForTests.exists(gameData.id + ".json"),
      s"${gameData.id} in ${IOForTests.files}?"
    )

  @Test def testSavedRandomGameIsSameAsPlayed(): Unit =
    val gameData = setUpGame(TestSize)
    gameData.playRandomGame(false)
    val savedGame = Games.readGame(IOForTests.open(gameData.id + ".json"))
    Assertions.assertEquals(Games(gameData.id), savedGame.success.value.game)

  @Test def testTooLongURLSetsStatus400WhenCreatingGame(): Unit =
    assertFailsWithStatus(s"http://localhost:$TestPort/new/123", 400)

  @Test def testTooLongURLSetsStatus414WhenRegisteringPlayer(): Unit =
    val newGameResponse = GameData.create(TestSize)
    assertFailsWithStatus(s"http://localhost:$TestPort/register/${newGameResponse.id}/@/XX", 404)

  @Test def testTooLongURLSetsStatus414WhenRegisteringPlayerEvenIfGameIdWrong(): Unit =
    assertFailsWithStatus(s"http://localhost:$TestPort/register/NOTID!/@/XX", 404)

  @Test def testTooLongURLSetsStatus414WhenSetting(): Unit =
    val gameData = setUpGame(TestSize)
    assertFailsWithStatus(
      s"http://localhost:$TestPort/set/${gameData.id}/12/12/12/X",
      404,
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )

  @Test def testTooLongURLSetsStatus414WhenSettingEvenIfNotReady(): Unit =
    val gameData = setUpGame(TestSize)
    assertFailsWithStatus(
      s"http://localhost:$TestPort/set/${gameData.id}/12/12/12/X",
      404,
      Map("Authentication" -> s"Bearer ${gameData.token(White)}")
    )

  @Test def testTooLongURLSetsStatus414WhenPassing(): Unit =
    val gameData = setUpGame(TestSize)
    assertFailsWithStatus(
      s"http://localhost:$TestPort/pass/${gameData.id}/X",
      404,
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )

  @Test def testTooLongURLSetsStatus414WhenFetchingStatus(): Unit =
    val gameData = setUpGame(TestSize)
    assertFailsWithStatus(
      s"http://localhost:$TestPort/status/${gameData.id}/X",
      404,
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )

  @Test def testTooLongURLSetsStatus414WhenFetchingStatusIfUnauthenticated(): Unit =
    val gameData = setUpGame(TestSize)
    assertFailsWithStatus(s"http://localhost:$TestPort/status/${gameData.id}/X", 404)

  @Test def testNonexistentGameSetsStatus404WhenRegisteringPlayer(): Unit =
    GameData.create(TestSize)
    assertFailsWithStatus(s"http://localhost:$TestPort/register/NOPE!!/@", 404)

  @Test def testNonexistentGameSetsStatus404WhenSetting(): Unit =
    val gameData = setUpGame(TestSize)
    assertFailsWithStatus(
      s"http://localhost:$TestPort/set/NOPE!!/1/1/1",
      404,
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )

  @Test def testNonexistentGameSetsStatus404WhenPassing(): Unit =
    val gameData = setUpGame(TestSize)
    assertFailsWithStatus(
      s"http://localhost:$TestPort/pass/NOPE!!",
      404,
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )

  @Test def testNonexistentGameSetsStatus404WhenFetchingStatus(): Unit =
    assertFailsWithStatus(s"http://localhost:$TestPort/status/NOPE!!", 404)

  @Test def testHealth(): Unit =
    val response = requests.get(s"http://localhost:$TestPort/health")
    Assertions.assertEquals("1", response.text())

  @Test def testHealthFailsWithExtraData(): Unit =
    assertFailsWithStatus(s"http://localhost:$TestPort/health/xyz", 404)

  @Test def testRegisterWithoutDebugDoesNotPassDebugInfo(): Unit =
    val newGameResponse = GameData.create(TestSize)
    val registerResponse = getPRR(s"${GameData.ServerURL}/register/${newGameResponse.id}/@")
    Assertions.assertFalse(registerResponse.debug.headers.nonEmpty)

  @Test def testSetStoneWithDebug(): Unit =
    val gameData = setUpGame(TestSize)
    val setResponse = getSR(
      s"${GameData.ServerURL}/set/${gameData.id}/1/1/1/d",
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )
    Assertions.assertTrue(setResponse.debug.headers.nonEmpty)

  @Test def testSetStoneWithoutDebugDoesNotPassDebugInfo(): Unit =
    val gameData = setUpGame(TestSize)
    val setResponse = getSR(
      s"${GameData.ServerURL}/set/${gameData.id}/1/1/1",
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )
    Assertions.assertFalse(setResponse.debug.headers.nonEmpty)

  @Test def testSetStoneWithDebugOnBigField(): Unit =
    val gameData = setUpGame(11)
    val setResponse = getSR(
      s"${GameData.ServerURL}/set/${gameData.id}/11/11/11/d",
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )
    Assertions.assertTrue(setResponse.debug.headers.nonEmpty)

  @Test def testPassWithDebug(): Unit =
    val gameData = setUpGame(TestSize)
    val passResponse = getSR(
      s"${GameData.ServerURL}/pass/${gameData.id}/d",
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )
    Assertions.assertTrue(passResponse.debug.headers.nonEmpty)

  @Test def testPassWithoutDebugDoesNotPassDebugInfo(): Unit =
    val gameData = setUpGame(TestSize)
    val passResponse = getSR(
      s"${GameData.ServerURL}/pass/${gameData.id}",
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )
    Assertions.assertFalse(passResponse.debug.headers.nonEmpty)

  @Test def testGetStatusWithDebug(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = getSR(
      s"${GameData.ServerURL}/status/${gameData.id}/d",
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )
    Assertions.assertTrue(statusResponse.debug.headers.nonEmpty)

  @Test def testGetStatusWithoutDebugDoesNotPassDebugInfo(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = getSR(
      s"${GameData.ServerURL}/status/${gameData.id}",
      Map("Authentication" -> s"Bearer ${gameData.token(Black)}")
    )
    Assertions.assertFalse(statusResponse.debug.headers.nonEmpty)

  @Test def testGetStatusWithDebugWithoutAuthDoesNotPassDebugInfo(): Unit =
    val gameData = setUpGame(TestSize)
    val statusResponse = getSR(s"${GameData.ServerURL}/status/${gameData.id}/d", Map())
    Assertions.assertFalse(statusResponse.debug.headers.nonEmpty, statusResponse.toString)

  @Test def testGetOpenGamesReturnsResponse(): Unit =
    val response = getOGR(s"${GameData.ServerURL}/openGames")
    Assertions.assertInstanceOf(classOf[OpenGamesResponse], response)

  @Test def testGetOpenGamesReturns404IfRouteHasTrailingSlash(): Unit =
    Assertions.assertThrows(
      classOf[java.io.FileNotFoundException],
      () => getOGR(s"${GameData.ServerURL}/openGames/")
    )

  @Test def testGetOpenGamesDoesNotReturnGameWithNoPlayer(): Unit =
    val newGameResponse = GameData.create(3)
    val response = getOGR(s"${GameData.ServerURL}/openGames")
    Assertions.assertFalse(response.ids.isEmpty)
    Assertions.assertFalse(response.ids.contains(newGameResponse.id))

  @Test def testGetOpenGamesReturnsOneRegisteredGame(): Unit =
    val newGameResponse = GameData.create(3)
    GameData.register(newGameResponse.id, Black)
    val response = getOGR(s"${GameData.ServerURL}/openGames")
    Assertions.assertFalse(response.ids.isEmpty)
    Assertions.assertTrue(response.ids.contains(newGameResponse.id))
    Assertions.assertTrue(response.games.contains(OpenGame(newGameResponse.id, 0.5)))

  @Test def testGetOpenGamesReturnsTheKomiOfEachGame(): Unit =
    val komis = List("", "?komi=6.5", "?komi=-0.5")
    val expected = komis.map { query =>
      val created = getGCR(s"${GameData.ServerURL}/new/3$query")
      GameData.register(created.id, Black)
      created.id
    }.zip(List(0.5, 6.5, -0.5)).map { case (id, komi) => OpenGame(id, komi) }
    val response = getOGR(s"${GameData.ServerURL}/openGames")
    for game <- expected do
      Assertions.assertTrue(response.games.contains(game), game.toString)
      Assertions.assertTrue(response.ids.contains(game.id), game.toString)

  @Test def testGetOpenGamesDoesNotReturnGameWithNoBlackPlayer(): Unit =
    val newGameResponse = GameData.create(3)
    GameData.register(newGameResponse.id, White)
    val response = getOGR(s"${GameData.ServerURL}/openGames")
    Assertions.assertFalse(response.ids.isEmpty)
    Assertions.assertFalse(response.ids.contains(newGameResponse.id))

  @Test def testGetOpenGamesDoesNotReturnGameWithTwoPlayers(): Unit =
    val newGameResponse = GameData.create(3)
    GameData.register(newGameResponse.id, Black)
    GameData.register(newGameResponse.id, White)
    val response = getOGR(s"${GameData.ServerURL}/openGames")
    Assertions.assertFalse(response.ids.isEmpty)
    Assertions.assertFalse(response.ids.contains(newGameResponse.id))

  @Test def testDoublePassReturnsGameOver(): Unit =
    val gameData: GameData = setUpGame(3)
    gameData.pass(Black)
    val statusResponse = gameData.pass(White)
    Assertions.assertTrue(statusResponse.over, statusResponse.toString)

  @Test def testSubsequentStatusRequestAfterDoublePassReturnsGameOver(): Unit =
    val gameData: GameData = setUpGame(3)
    gameData.pass(Black)
    gameData.pass(White)
    val statusResponse = gameData.status()
    Assertions.assertTrue(statusResponse.over, statusResponse.toString)

  private def bodyOf(path: String, header: Map[String, String]): String =
    requests.get(s"${GameData.ServerURL}$path", headers = header).text()

  /** Plays the `positions` on a board of `size` and ends the game with two passes, and checks that
    * only the end of the game names the winner, also when the status of the finished game is
    * fetched later from the archive and when it is replayed.
    */
  private def assertWinnerOnlyWhenOver(
      size: Int,
      query: String,
      positions: List[GamePositions.Position],
      winner: Color
  ): Unit =
    val gameId = getGCR(s"${GameData.ServerURL}/new/$size$query").id
    val black = GameData.register(gameId, Black).authToken
    val white = GameData.register(gameId, White).authToken
    def authorized(path: String, token: String): String =
      bodyOf(path, Map("Authentication" -> s"Bearer $token"))
    val setResponses = GamePositions.withTokens(black, white, positions).map {
      case (token, (x, y, z)) => authorized(s"/set/$gameId/$x/$y/$z", token)
    }
    val passes = GamePositions.passingTokens(black, white, positions)
      .map(token => authorized(s"/pass/$gameId", token))
    StatusAssertions.assertWinnerOnlyWhenOver(
      setResponses ++ passes,
      List(bodyOf(s"/status/$gameId", Map())),
      count => bodyOf(s"/status/$gameId/$count", Map()),
      winner
    )

  @Test def testWinnerWithoutKomiIsBlack(): Unit =
    assertWinnerOnlyWhenOver(3, "", GamePositions.BlackLeadsByOne, Black)

  @Test def testWinnerWithKomiHalfIsBlack(): Unit =
    assertWinnerOnlyWhenOver(3, "?komi=0.5", GamePositions.BlackLeadsByOne, Black)

  @Test def testWinnerWithLargeKomiIsWhite(): Unit =
    assertWinnerOnlyWhenOver(3, "?komi=6.5", GamePositions.BlackLeadsByOne, White)

  @Test def testWinnerOfEmptyBoardWithNegativeKomiIsBlack(): Unit =
    assertWinnerOnlyWhenOver(3, "?komi=-0.5", GamePositions.EmptyBoard, Black)

  @Test def testWinnerOfEmptyBoardWithKomiHalfIsWhite(): Unit =
    assertWinnerOnlyWhenOver(3, "?komi=0.5", GamePositions.EmptyBoard, White)

  @Test def testCaptureDoesNotMakeWhiteWin(): Unit =
    assertWinnerOnlyWhenOver(5, "?komi=-2.5", GamePositions.BeforeKo, Black)

  @Test def testGameOverAfterFullNumberOfMoves(): Unit =
    val gameData: GameData = setUpGame(3)
    val positions = for x <- 1 to 3; y <- 1 to 3; z <- 1 to 3 yield Position(x, y, z)
    val _ = positions.foldLeft[Color](Black) { (color, position) =>
      val _ =
        try gameData.set(Move(position, color))
        catch case _: RequestFailedException => gameData.pass(color)
      !color
    }

    val statusResponse = gameData.status()
    Assertions.assertTrue(statusResponse.over, statusResponse.toString)

  @Test def testSettingTheSameColorTwiceGivesError(): Unit =
    val gameData: GameData = setUpGame(3)
    gameData.set(Move(Position(1, 1, 1), Black))
    Assertions.assertThrows(
      classOf[RequestFailedException],
      () => gameData.set(Move(Position(1, 1, 1), Black))
    )

  @Test def testSettingTheSameColorTwiceErrorMessageContainsWhy(): Unit =
    val gameData: GameData = setUpGame(3)
    gameData.set(Move(Position(1, 1, 1), Black))
    try
      gameData.set(Move(Position(1, 1, 2), Black))
    catch
      case e: RequestFailedException =>
        Assertions.assertEquals(Status.BadRequest.code, e.response.statusCode)
        Assertions.assertTrue(
          e.response.text().contains(classOf[NotReadyToSet].getSimpleName),
          e.response.text()
        )

  @Test def testSettingToSuicideErrorMessageContainsWhy(): Unit =
    val gameData: GameData = setUpGame(3)
    playListOfMoves(
      gameData,
      List(
        Move(Position(1, 1, 2), Black),
        Pass(White),
        Move(Position(1, 2, 1), Black),
        Pass(White),
        Move(Position(2, 1, 1), Black)
      )
    )
    try
      gameData.set(Move(Position(1, 1, 1), White))
    catch
      case e: RequestFailedException =>
        Assertions.assertEquals(Status.BadRequest.code, e.response.statusCode)
        Assertions.assertTrue(
          e.response.text().contains(classOf[Suicide].getSimpleName),
          e.response.text()
        )

  @Test def testSettingOutsideBoardErrorMessageContainsWhy(): Unit =
    val gameData: GameData = setUpGame(3)
    try
      gameData.set(Move(Position(1, 1, 4), Black))
    catch
      case e: RequestFailedException =>
        Assertions.assertEquals(Status.BadRequest.code, e.response.statusCode)
        Assertions.assertTrue(e.response.text().contains(classOf[OutsideBoard].getSimpleName))

  @Test def testSettingAfterGameOverErrorMessageContainsWhy(): Unit =
    val gameData: GameData = setUpGame(3)
    gameData.pass(Black)
    gameData.pass(White)
    try
      gameData.set(Move(Position(1, 1, 1), Black))
    catch
      case e: RequestFailedException =>
        Assertions.assertEquals(Status.Gone.code, e.response.statusCode)
        Assertions.assertTrue(e.response.text().contains(classOf[GameOver].getSimpleName))

  @Test def testAddedGameIsNotWrittenBeforeFirstMove(): Unit =
    val gameData: GameData = setUpGame(3)
    Assertions.assertFalse(fileIO.getActiveGames.contains(gameData.id))

  @Test def testAddedGameIsWrittenAfterFirstMove(): Unit =
    val gameData: GameData = setUpGame(3)
    gameData.set(Move(Position(1, 1, 1), Black))
    Assertions.assertTrue(fileIO.getActiveGames.contains(gameData.id))

  @Test def testFinishedGameIsNoLongerActive(): Unit =
    // checks this game's id, not the number of active games: other suites add games in parallel
    val gameData: GameData = setUpGame(3)
    Assertions.assertTrue(Games.activeGameIds.exists(_ == gameData.id))
    gameData.pass(Black)
    gameData.pass(White)
    Assertions.assertFalse(Games.activeGameIds.exists(_ == gameData.id))

  @Test def testFinishedGameIsListedAsArchived(): Unit =
    val gameData: GameData = setUpGame(3)
    Assertions.assertFalse(Games.archivedGameIds.exists(_ == gameData.id))
    gameData.pass(Black)
    gameData.pass(White)
    Assertions.assertTrue(Games.archivedGameIds.exists(_ == gameData.id))

  @Test def testFinishedGameIsMovedToArchiveFolder(): Unit =
    val gameData: GameData = setUpGame(3)
    gameData.pass(Black)
    gameData.pass(White)
    Assertions.assertTrue(
      fileIO.getArchivedGames.contains(gameData.id),
      s"${fileIO.getArchivedGames} does not contain ${gameData.id}"
    )
    Assertions.assertFalse(fileIO.getActiveGames.contains(gameData.id))

  /** White's move and Black's last move right after it, as two bots play: Black's move ends and
    * archives the game while White's move may still be saving it. The finished game stays
    * loadable, which it was not when the two saves overlapped (a 404 for its status).
    */
  @Test def testLastMoveDuringSaveOfPreviousMoveLeavesFinishedGame(): Unit =
    val before = gameBeforeLastTwoMoves(OverlappingSize)
    val failures = (1 to OverlappingGames).flatMap(_ => overlapLastTwoMoves(before))
    Assertions.assertEquals(List(), failures.toList)

  /** Plays the last two moves after `before` overlapping, the first in another thread and the
    * second as soon as the first is made; a description of what went wrong, if anything did.
    */
  private def overlapLastTwoMoves(before: Game): Option[String] =
    RateLimiter.reset()
    val gameData = setUpGame(before.size)
    Games.add(gameData.id, before)
    val previous = Future(Games.update(gameData.id)(_.makeMove(Pass(White))))(using global)
    awaitMoves(gameData.id, before.moves.length + 1, System.currentTimeMillis() + Timeout.toMillis)
    val lastMove = Move(fillingPosition(before, before.moves.length + 1), Black)
    val last = Games.update(gameData.id)(_.makeMove(lastMove))
    val previousResult = Await.result(previous, Timeout)
    val status = Try(gameData.status(White))
    val archived = Try(Games(gameData.id).moves.length)
    val strayFile = fileIO.getActiveGames.contains(gameData.id)
    if previousResult.isSuccess && last.isSuccess && status.toOption.exists(_.over) &&
      archived == Success(before.moves.length + 2) && !strayFile
    then None
    else
      val results = s"${previousResult.isSuccess}, ${last.isSuccess}"
      val over = status.map(_.over)
      Some(s"${gameData.id}: moves $results, over $over, archive $archived, stray $strayFile")

  /** A game of `size` before its last two moves: Black fills the board in order while White
    * passes, so that White's pass and Black's stone after it end the game by the number of moves.
    */
  private def gameBeforeLastTwoMoves(size: Int): Game =
    val start = Game.start(size).success.value
    (0 until size * size * size - 2).foldLeft(start) { (game, index) =>
      if index % 2 == 0 then game.makeMove(Move(fillingPosition(game, index), Black)).success.value
      else game.makeMove(Pass(White)).success.value
    }

  /** The point that Black takes at move `index` of [[gameBeforeLastTwoMoves]]. */
  private def fillingPosition(game: Game, index: Int): Position =
    game.goban.allPositions(index / 2)

  /** Waits until the active game `gameId` has `count` moves, is no longer active, or `deadline`. */
  @tailrec private def awaitMoves(gameId: String, count: Int, deadline: Long): Unit =
    val moves = Games.activeGame(gameId).fold(count)(_.moves.length)
    if moves < count && System.currentTimeMillis() < deadline then
      awaitMoves(gameId, count, deadline)

  @Test def testRegisterInArchivedGameIsGoneAndRegistersNobody(): Unit =
    val gameData: GameData = setUpGame(3)
    gameData.pass(Black)
    gameData.pass(White)
    for color <- List("@", "O") do
      assertFailsWithStatus(
        s"http://localhost:$TestPort/register/${gameData.id}/$color",
        Status.Gone.code
      )
    Assertions.assertEquals(None, Players.get(gameData.id))
    Assertions.assertFalse(Tokens.allTokens.values.exists(_.gameId == gameData.id))

  @Test def testCursorPositioningInRealGame(): Unit =
    import go3d.client.gdx.playerLastMove
    val gameData: GameData = setUpGame(3)

    // Black makes first move
    gameData.set(Black, 2, 2, 2)

    // Verify via status endpoint that move was recorded
    val status1 = gameData.status()
    Assertions.assertEquals(1, status1.game.moves.length)

    // Verify cursor logic for Black client
    val blackOwnCursor = status1.game.playerLastMove(Some(Black))
    val blackOpponentCursor = status1.game.playerLastMove(Some(!Black))
    Assertions.assertEquals(Some(Position(2, 2, 2)), blackOwnCursor)
    Assertions.assertEquals(None, blackOpponentCursor)

    // White makes second move
    gameData.set(White, 3, 3, 3)

    val status2 = gameData.status()
    Assertions.assertEquals(2, status2.game.moves.length)

    // Verify cursor logic for both clients
    val blackOwnCursor2 = status2.game.playerLastMove(Some(Black))
    val blackOpponentCursor2 = status2.game.playerLastMove(Some(!Black))
    Assertions.assertEquals(Some(Position(2, 2, 2)), blackOwnCursor2)
    Assertions.assertEquals(Some(Position(3, 3, 3)), blackOpponentCursor2)

    val whiteOwnCursor = status2.game.playerLastMove(Some(White))
    val whiteOpponentCursor = status2.game.playerLastMove(Some(!White))
    Assertions.assertEquals(Some(Position(3, 3, 3)), whiteOwnCursor)
    Assertions.assertEquals(Some(Position(2, 2, 2)), whiteOpponentCursor)

  @Test def testCursorPositioningMultiMoveSequence(): Unit =
    import go3d.client.gdx.playerLastMove
    val gameData: GameData = setUpGame(5)

    val moves = List(
      (Black, Position(3, 3, 3)),
      (White, Position(4, 4, 4)),
      (Black, Position(2, 2, 2)),
      (White, Position(5, 5, 5)),
      (Black, Position(1, 1, 1))
    )

    val noMoves = (Option.empty[Position], Option.empty[Position])
    val _ = moves.foldLeft(noMoves) { case ((blackBefore, whiteBefore), (color, position)) =>
      gameData.set(color, position.x, position.y, position.z)

      val lastBlackMove = if color == Black then Some(position) else blackBefore
      val lastWhiteMove = if color == Black then whiteBefore else Some(position)

      val status = gameData.status()

      // Verify Black client's view
      val blackOwn = status.game.playerLastMove(Some(Black))
      val blackOpponent = status.game.playerLastMove(Some(!Black))
      Assertions.assertEquals(lastBlackMove, blackOwn)
      Assertions.assertEquals(lastWhiteMove, blackOpponent)

      // Verify White client's view
      val whiteOwn = status.game.playerLastMove(Some(White))
      val whiteOpponent = status.game.playerLastMove(Some(!White))
      Assertions.assertEquals(lastWhiteMove, whiteOwn)
      Assertions.assertEquals(lastBlackMove, whiteOpponent)
      (lastBlackMove, lastWhiteMove)
    }

  @Test def testReplayEndpointReturnsMidGameState(): Unit =
    val gameSize = 5
    val newJson = Source.fromURL(s"http://localhost:$TestPort/new/$gameSize").mkString
    val gameId = decode[go3d.server.GameCreatedResponse](newJson).toOption.value.id

    val blackJson = Source.fromURL(s"http://localhost:$TestPort/register/$gameId/@").mkString
    val blackToken =
      decode[go3d.server.PlayerRegisteredResponse](blackJson).toOption.value.authToken
    val whiteJson = Source.fromURL(s"http://localhost:$TestPort/register/$gameId/O").mkString

    requests.get(
      s"http://localhost:$TestPort/set/$gameId/1/1/1",
      headers = Map("Authentication" -> s"Bearer $blackToken")
    )

    val move2Token =
      decode[go3d.server.PlayerRegisteredResponse](whiteJson).toOption.value.authToken
    requests.get(
      s"http://localhost:$TestPort/set/$gameId/2/2/2",
      headers = Map("Authentication" -> s"Bearer $move2Token")
    )

    val at0 = decode[go3d.server.StatusResponse](
      Source.fromURL(s"http://localhost:$TestPort/status/$gameId/0").mkString
    ).toOption.value
    Assertions.assertEquals(0, at0.game.moves.length)

    val at1 = decode[go3d.server.StatusResponse](
      Source.fromURL(s"http://localhost:$TestPort/status/$gameId/1").mkString
    ).toOption.value
    Assertions.assertEquals(1, at1.game.moves.length)
    Assertions.assertEquals(go3d.Black, at1.game.at(go3d.Position(1, 1, 1)))

    val at2 = decode[go3d.server.StatusResponse](
      Source.fromURL(s"http://localhost:$TestPort/status/$gameId/2").mkString
    ).toOption.value
    Assertions.assertEquals(2, at2.game.moves.length)

def playListOfMoves(gameData: GameData, moves: Iterable[Move | Pass]): StatusResponse =
  moves.map {
    case m: Move => gameData.set(m)
    case p: Pass => gameData.pass(p.color)
  }.last

def randomChoice[T](elements: List[T]): T = elements((new Random).nextInt(elements.length))

def getJson(url: String): Source = Source.fromURL(url)

def getPRR(url: String): PlayerRegisteredResponse =
  decode[PlayerRegisteredResponse](getJson(url).mkString) match
    case Right(v) => v
    case Left(e) => sys.error(e.getMessage)

def getGCR(url: String): GameCreatedResponse =
  decode[GameCreatedResponse](getJson(url).mkString) match
    case Right(v) => v
    case Left(e) => sys.error(e.getMessage)

def getSR(url: String, header: Map[String, String]): StatusResponse =
  decode[StatusResponse](requests.get(url, headers = header).text()) match
    case Right(v) => v
    case Left(e) => sys.error(e.getMessage)

def getOGR(url: String): OpenGamesResponse =
  decode[OpenGamesResponse](getJson(url).mkString) match
    case Right(v) => v
    case Left(e) => sys.error(e.getMessage)

def setUpGame(size: Int): GameData =
  val newGameResponse = GameData.create(size)
  val blackRegistered = GameData.register(newGameResponse.id, Black)
  val whiteRegistered = GameData.register(newGameResponse.id, White)
  val tokens = Map(Black -> blackRegistered.authToken, White -> whiteRegistered.authToken)
  GameData(newGameResponse.id, tokens)

def gameWithBlackAt111(size: Int): StatusResponse =
  setUpGame(size).set(Move(Position(1, 1, 1), Black))

def assertFailsWithStatus(url: String, expectedStatus: Int): Unit =
  assertFailsWithStatus(url, expectedStatus, Map())

def assertFailsWithStatus(url: String, expectedStatus: Int, headers: Map[String, String]): Unit =
  Try(requests.get(url, headers = headers)) match
    case Success(_) => Assertions.fail("request unexpectedly succeeded")
    case Failure(e: RequestFailedException) => Assertions.assertEquals(
        expectedStatus,
        e.response.statusCode,
        e.response.text()
      )
    case Failure(e) => Assertions.fail(
        s"expected RequestFailedException, got ${e.getClass.getSimpleName}"
      )
