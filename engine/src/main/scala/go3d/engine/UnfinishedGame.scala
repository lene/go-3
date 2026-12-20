package go3d.engine

import cats.syntax.all.*
import go3d.{Game, Move, Pass}
import io.circe.Json
import io.circe.parser.parse
import io.circe.syntax.EncoderOps

import java.nio.file.{Files, Path}
import scala.util.{Failure, Success, Try}

/** A game of self-play or of a match that is being played, with each of its moves saved to the
  * file at `path` (`docs/self-play-records.md`, Unfinished games), so that a run killed in the
  * middle of it goes on from there. `game` is the position to play on from, `visits` are the root
  * visits of its moves so far, and `seed` is that of the moves to come.
  */
final class UnfinishedGame private (
    path: Path,
    val game: Game,
    val visits: Vector[Vector[ActionVisits]],
    val seed: Long
):
  /** Appends `move` with the root `visits` of its search, none for a game of a match. */
  def save(move: Move | Pass, visits: Vector[ActionVisits]): Try[Unit] =
    JsonLines.append(path, UnfinishedGame.line(Encoding.action(move, game.size), visits))

  /** Deletes the file, once the result of the finished game is stored. */
  def delete(): Try[Unit] = Try(Files.deleteIfExists(path)).void

object UnfinishedGame:
  private type Position = (Game, Vector[Vector[ActionVisits]])

  /** The game saved at `path`, or a new one at `start` if there is none. A file that is of a game
    * with another size, komi, `simulations` or `seed`, or that does not replay, is replaced: that
    * costs one game, where a failure would stop every later run. A last line without its line
    * end, cut off when the run was killed, is dropped.
    *
    * A game that goes on draws from a seed of its own, made of `seed` and the moves played: the
    * state of the random generator is not saved, so it is not move for move the game that one
    * run would have played.
    */
  def open(path: Path, start: Game, simulations: Int, seed: Long): Try[UnfinishedGame] =
    val first = header(start, simulations, seed).noSpaces
    val saved =
      if !Files.exists(path) then Success(None)
      else
        JsonLines.complete(path).flatMap(replay(_, first, start)).map(Option(_)).recover { error =>
          println(s"$path does not go on, its game starts again: ${error.getMessage}")
          None
        }
    saved.flatMap {
      case Some((game, visits)) =>
        val played = game.moves.length
        val next = if played == 0 then seed else Parallel.seed(s"$seed/$played")
        Success(UnfinishedGame(path, game, visits, next))
      case None =>
        JsonLines.replace(path, s"$first\n").as(UnfinishedGame(path, start, Vector(), seed))
    }

  /** Prints how many of the games at `paths` go on from their saved moves, if any do. */
  def announce(paths: Seq[Path]): Unit =
    val count = paths.count(Files.exists(_))
    if count > 0 then println(s"$count unfinished games go on from their saved moves")

  private def header(start: Game, simulations: Int, seed: Long): Json =
    Json.obj(
      "size" -> Json.fromInt(start.size),
      "komi" -> Json.fromDoubleOrNull(start.komi),
      "simulations" -> Json.fromInt(simulations),
      "seed" -> Json.fromLong(seed)
    )

  private def line(action: Int, visits: Vector[ActionVisits]): Json =
    Json.obj(
      "action" -> Json.fromInt(action),
      "visits" -> visits.map(pair => (pair.action, pair.visits)).asJson
    )

  private def replay(lines: List[String], header: String, start: Game): Try[Position] =
    lines match
      case first :: moves if first == header =>
        val none: Position = (start, Vector())
        moves.foldLeftM(none)(replayMove)
      case _ => Failure(IllegalStateException("it is of another game"))

  private def replayMove(position: Position, line: String): Try[Position] =
    val (game, visits) = position
    for
      cursor <- parse(line).map(_.hcursor).toTry
      action <- cursor.get[Int]("action").toTry
      pairs <- cursor.get[Vector[(Int, Int)]]("visits").toTry
      move <- moveOf(action, game)
      next <- game.makeMove(move)
    yield (next, visits :+ pairs.map(ActionVisits(_, _)))

  private def moveOf(action: Int, game: Game): Try[Move | Pass] =
    val pass = Encoding.passAction(game.size)
    if action == pass then Success(Pass(game.moveColor))
    else if action >= 0 && action < pass then
      Success(Move(Encoding.position(action, game.size), game.moveColor))
    else Failure(IllegalStateException(s"$action is not an action of size ${game.size}"))
