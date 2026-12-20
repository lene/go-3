package go3d.engine

import go3d.{Black, Game, Move, Pass, White}
import org.junit.jupiter.api.{AfterEach, Assertions, Test}
import org.scalatest.TryValues.*

import java.io.ByteArrayOutputStream
import java.nio.file.{Files, StandardOpenOption}
import java.util.Comparator
import scala.jdk.CollectionConverters.*
import scala.util.Using

class TestUnfinishedGame:

  private val dir = Files.createTempDirectory("unfinished")
  private val path = dir.resolve("game.moves.jsonl")
  private val start = Game.start(5, 4.5).success.value
  private val moves = Vector[Move | Pass](Move(1, 1, 1, Black), Pass(White), Move(5, 4, 3, Black))
  private val visits = Vector(
    Vector(ActionVisits(0, 4), ActionVisits(7, 2)),
    Vector(ActionVisits(Encoding.passAction(5), 6)),
    Vector(ActionVisits(117, 6))
  )

  @AfterEach def deleteFiles(): Unit =
    Using.resource(Files.walk(dir))(
      _.sorted(Comparator.reverseOrder()).iterator.asScala.foreach(Files.delete)
    )

  private def opened(simulations: Int, seed: Long): UnfinishedGame =
    UnfinishedGame.open(path, start, simulations, seed).success.value

  /** A file with [[moves]] and [[visits]] of a game with 6 simulations and the seed 1. */
  private def saveMoves(): Unit =
    val game = opened(6, 1L)
    moves.zip(visits).foreach((move, visits) => game.save(move, visits).success.value)

  private def movesOf(game: UnfinishedGame): Vector[Move | Pass] = game.game.moves.toVector

  @Test def testNewGameStartsAtTheStartWithItsSeed(): Unit =
    val game = opened(6, 1L)
    Assertions.assertEquals((start, Vector(), 1L), (game.game, game.visits, game.seed))

  @Test def testSavedGameGoesOnWithItsMovesAndVisits(): Unit =
    saveMoves()
    val game = opened(6, 1L)
    Assertions.assertEquals((moves, visits), (movesOf(game), game.visits))
    Assertions.assertEquals(played(5, 4.5, moves*), game.game)
    // it must not draw the numbers of its first moves again
    Assertions.assertNotEquals(1L, game.seed)

  @Test def testGameGoesOnMoreThanOnce(): Unit =
    saveMoves()
    opened(6, 1L).save(Pass(White), visits(1)).success.value
    Assertions.assertEquals(moves :+ Pass(White), movesOf(opened(6, 1L)))

  @Test def testLastLineThatWasCutOffIsDropped(): Unit =
    saveMoves()
    Files.writeString(path, """{"action":3,"vis""", StandardOpenOption.APPEND)
    Assertions.assertEquals(moves, movesOf(opened(6, 1L)))
    // the next move is on a line of its own
    opened(6, 1L).save(Pass(White), visits(1)).success.value
    Assertions.assertEquals(moves :+ Pass(White), movesOf(opened(6, 1L)))

  @Test def testGameOfOtherSettingsStartsAgain(): Unit =
    Seq((7, 1L), (6, 2L)).foreach { (simulations, seed) =>
      saveMoves()
      Assertions.assertEquals(Vector(), movesOf(opened(simulations, seed)))
      Files.delete(path)
    }

  @Test def testDamagedFileStartsItsGameAgainAndSaysSo(): Unit =
    val occupied = """{"action":0,"visits":[]}"""
    val outside = """{"action":126,"visits":[]}"""
    Seq("no JSON", "{}", """{"action":3}""", occupied, outside).foreach { line =>
      saveMoves()
      Files.writeString(path, s"$line\n", StandardOpenOption.APPEND)
      val stdout = ByteArrayOutputStream()
      val game = Console.withOut(stdout)(opened(6, 1L))
      Assertions.assertEquals(Vector(), movesOf(game), line)
      Assertions.assertEquals(1L, game.seed)
      Assertions.assertTrue(stdout.toString.contains(path.toString), stdout.toString)
      Assertions.assertEquals(1, Files.readAllLines(path).size)
      Files.delete(path)
    }

  @Test def testDeletedGameLeavesNoFile(): Unit =
    saveMoves()
    opened(6, 1L).delete().success.value
    Assertions.assertFalse(Files.exists(path))
