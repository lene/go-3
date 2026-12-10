package go3d.engine

import cats.syntax.all.*
import io.circe.parser.parse
import io.circe.{Decoder, HCursor, Json}

import java.nio.charset.StandardCharsets
import java.nio.file.{Files, Path, StandardCopyOption, StandardOpenOption}
import scala.util.{Failure, Success, Try}

/** The games of a match that finished, one JSON line per game in the candidate's directory
  * (`docs/model-contract.md`, Storage), so that `--resume` plays only the others. Each line
  * carries the game's number and result and the match's seed, games and simulations, which a
  * resumed match must share. The file moves with the candidate's directory and is not published.
  */
final class MatchProgress private (val path: Path, options: MatchOptions):

  /** Appends the line of game `number` with `result`. The games of a match finish in parallel,
    * so each line is written whole under the lock of this file.
    */
  def append(number: Int, result: GameResult): Try[Unit] =
    val line = MatchProgress.line(options, number, result).noSpaces
    synchronized {
      Try(Files.writeString(
        path,
        s"$line\n",
        StandardCharsets.UTF_8,
        StandardOpenOption.CREATE,
        StandardOpenOption.APPEND
      )).void
    }

object MatchProgress:
  val FileName: String = "match-progress.jsonl"

  /** The progress file of the candidate of `options` in the model store `store`. */
  def path(store: Path, options: MatchOptions): Path =
    OnnxModel.candidateDir(store, options.size, options.generation).resolve(FileName)

  /** The progress file of the match of `options` in `store`, and the games it records by number.
    * Without `resume`, a file that exists fails, before anything is played; with it, its lines
    * must be those of a match with the seed, games and simulations of `options`. A last line
    * without its line end, from a copy taken while it was written, is cut off: that game is
    * played again.
    */
  def open(store: Path, options: MatchOptions): Try[(MatchProgress, Map[Int, GameResult])] =
    val file = path(store, options)
    val recorded =
      if !Files.exists(file) then Success(Map[Int, GameResult]())
      else if !options.resume then
        Failure(IllegalStateException(s"$file exists: --resume finishes that match"))
      else
        for
          text <- Try(Files.readString(file, StandardCharsets.UTF_8))
          complete = text.substring(0, text.lastIndexOf('\n') + 1)
          lines <- complete.linesIterator.toList.traverse(decode(file, _))
          games <- lines.traverse(ofTheMatch(file, options, _))
          _ <- if complete == text then Success(()) else replace(file, complete)
        yield games.toMap
    recorded.map(MatchProgress(file, options) -> _)

  /** The line of game `number` of the match of `options`, with `result`. */
  def line(options: MatchOptions, number: Int, result: GameResult): Json =
    Json.obj(
      "game" -> Json.fromInt(number),
      "candidate_is_black" -> Json.fromBoolean(result.candidateIsBlack),
      "candidate_won" -> Json.fromBoolean(result.candidateWon),
      "seed" -> Json.fromLong(options.seed),
      "games" -> Json.fromInt(options.games),
      "simulations" -> Json.fromInt(options.simulations)
    )

  /** A line of a progress file: the game, its result and the options of its match. */
  private final case class Line(
      number: Int,
      result: GameResult,
      seed: Long,
      games: Int,
      simulations: Int
  )

  private given Decoder[Line] = (cursor: HCursor) =>
    for
      number <- cursor.downField("game").as[Int]
      candidateIsBlack <- cursor.downField("candidate_is_black").as[Boolean]
      candidateWon <- cursor.downField("candidate_won").as[Boolean]
      seed <- cursor.downField("seed").as[Long]
      games <- cursor.downField("games").as[Int]
      simulations <- cursor.downField("simulations").as[Int]
    yield Line(number, GameResult(candidateIsBlack, candidateWon), seed, games, simulations)

  private def decode(file: Path, text: String): Try[Line] =
    parse(text).flatMap(_.as[Line]).leftMap(error =>
      IllegalStateException(s"$file has a line that is not a game of a match: $text ($error)")
    ).toTry

  private def ofTheMatch(file: Path, options: MatchOptions, line: Line): Try[(Int, GameResult)] =
    val expected = (options.seed, options.games, options.simulations)
    if (line.seed, line.games, line.simulations) != expected then
      val recorded = s"seed ${line.seed}, ${line.games} games, ${line.simulations} simulations"
      val simulations = options.simulations
      val wanted = s"seed ${options.seed}, ${options.games} games, $simulations simulations"
      Failure(IllegalStateException(s"$file is of another match: $recorded, not $wanted"))
    else if line.number < 0 || line.number >= options.games then
      Failure(IllegalStateException(s"$file records game ${line.number} of ${options.games}"))
    else Success(line.number -> line.result)

  /** Replaces `file` with `text`, through a hidden file next to it that the state mirror skips. */
  private def replace(file: Path, text: String): Try[Unit] =
    val partial = file.resolveSibling(s".${file.getFileName}.tmp")
    Try {
      Files.writeString(partial, text, StandardCharsets.UTF_8)
      Files.move(partial, file, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    }.void
