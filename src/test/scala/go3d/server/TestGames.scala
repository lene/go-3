package go3d.server

import go3d.BadColor
import go3d.Black
import go3d.Move
import go3d.White
import org.junit.jupiter.api.{Assertions, Test}
import org.scalatest.TryValues.*

import scala.concurrent.ExecutionContext.global
import scala.concurrent.duration.DurationInt
import scala.concurrent.{Await, Future}
import scala.util.Try

class TestGames:

  @Test def testRegisterEmptyColorFails(): Unit =
    val gameId = registerGame(3)
    Assertions.assertInstanceOf(
      classOf[BadColor],
      Games.registerPlayer(gameId, go3d.Empty).failure.exception
    )
    Assertions.assertFalse(Players.isDuplicate(gameId, go3d.Empty))
    Games.deleteGame(gameId)

  @Test def testAddedGameIsStored(): Unit =
    val gameId = registerGame(3)
    Assertions.assertTrue(Games.contains(gameId))

  @Test def testDeleteGameRemovesFromActive(): Unit =
    val gameId = registerGame(3)
    Games.registerPlayer(gameId, Black).success.value
    Games.deleteGame(gameId)
    Assertions.assertFalse(Games.activeGameIds.exists(_ == gameId))

  @Test def testDeleteGameNotContained(): Unit =
    val gameId = registerGame(3)
    Games.registerPlayer(gameId, Black).success.value
    Games.deleteGame(gameId)
    Assertions.assertFalse(Games.contains(gameId))

  @Test def testExpireStaleGamesKeepsActiveGames(): Unit =
    val gameId = registerGame(3)
    Games.registerPlayer(gameId, Black).success.value
    Games.expireStaleGames(Long.MaxValue, shortInactiveMs = Long.MaxValue)
    Assertions.assertTrue(Games.contains(gameId))

  @Test def testZeroMoveGamesExpireAfterATwelfthOfTheTimeout(): Unit =
    val zeroMoves = registerGame(3)
    val oneMove = registerGame(3)
    // players first: with a save directory set by an earlier suite, a move saves the game
    Games.registerPlayer(oneMove, Black).success.value
    Games.registerPlayer(oneMove, White).success.value
    Games.update(oneMove)(_.makeMove(Move(1, 1, 1, Black))).success.value
    Thread.sleep(200)
    // a twelfth of 1800 ms is 150 ms, less than the wait; the timeout itself is far above it
    Games.expireStaleGames(1800)
    Assertions.assertFalse(Games.activeGameIds.exists(_ == zeroMoves))
    Assertions.assertTrue(Games.activeGameIds.exists(_ == oneMove))
    Games.deleteGame(oneMove)

  @Test def testExpireStaleGamesSurvivesConcurrentDeletes(): Unit =
    val deleter = Future((1 to 2000).foreach(_ => Games.deleteGame(registerGame(3))))(using global)
    val expiry = Try(
      while !deleter.isCompleted do Games.expireStaleGames(Long.MaxValue, Long.MaxValue)
    )
    Await.result(deleter, 1.minute)
    Assertions.assertTrue(expiry.isSuccess, expiry.failed.map(_.toString).getOrElse(""))
