package go3d.engine

import cats.syntax.all.*
import io.circe.parser.parse
import io.circe.{Decoder, HCursor, Json}

import java.nio.file.{Files, Path}
import scala.util.{Failure, Success, Try}

/** The games of a match that finished, one JSON line per game in the candidate's directory
  * (`docs/model-contract.md`, Storage), so that `--resume` plays only the others. Each line
  * carries the game's number and result and the match's seed, games, simulations and komi, which
  * a resumed match must share. The file moves with the candidate's directory and is not published.
  */
final class MatchProgress private (val path: Path, options: MatchOptions, komi: Double):

  /** The file of the moves of game `number` while it is played ([[UnfinishedGame]]). */
  def gamePath(number: Int): Path = path.resolveSibling(s"match-game-$number.moves.jsonl")

  /** Appends the line of game `number` with `result`. The games of a match finish in parallel,
    * so each line is written whole under the lock of this file.
    */
  def append(number: Int, result: GameResult): Try[Unit] =
    val line = MatchProgress.line(options, komi, number, result)
    synchronized(JsonLines.append(path, line))

object MatchProgress:
  val FileName: String = "match-progress.jsonl"

  /** The progress file of the candidate of `options` in the model store `store`. */
  def path(store: Path, options: MatchOptions): Path =
    OnnxModel.candidateDir(store, options.size, options.generation).resolve(FileName)

  /** The progress file of the match of `options` at `komi` in `store`, and the games it records by
    * number. Without `resume`, a file that exists, this one or that of an [[UnfinishedGame]],
    * fails before anything is played; with it, its lines must be those of a match with the seed,
    * games and simulations of `options` and at `komi`. A line without a komi, from before 0.8.8,
    * is of a match at the candidate's. A last line without its line end is cut off
    * ([[JsonLines.complete]]).
    */
  def open(
      store: Path,
      options: MatchOptions,
      komi: Double
  ): Try[(MatchProgress, Map[Int, GameResult])] =
    val progress = MatchProgress(path(store, options), options, komi)
    val file = progress.path
    val earlier = file +: (0 until options.games).map(progress.gamePath)
    val recorded =
      if options.resume && Files.exists(file) then
        for
          complete <- JsonLines.complete(file)
          lines <- complete.traverse(decode(file, _))
          games <- lines.traverse(ofTheMatch(file, options, komi, _))
        yield games.toMap
      else
        earlier.find(path => !options.resume && Files.exists(path))
          .fold[Try[Map[Int, GameResult]]](Success(Map()))(path =>
            Failure(IllegalStateException(s"$path exists: --resume finishes that match"))
          )
    recorded.map(progress -> _)

  /** The line of game `number` of the match of `options` at `komi`, with `result`. */
  def line(options: MatchOptions, komi: Double, number: Int, result: GameResult): Json =
    Json.obj(
      "game" -> Json.fromInt(number),
      "candidate_is_black" -> Json.fromBoolean(result.candidateIsBlack),
      "candidate_won" -> Json.fromBoolean(result.candidateWon),
      "margin" -> result.margin.fold(Json.Null)(Json.fromInt),
      "seed" -> Json.fromLong(options.seed),
      "games" -> Json.fromInt(options.games),
      "simulations" -> Json.fromInt(options.simulations),
      "komi" -> Json.fromDoubleOrNull(komi)
    )

  /** A line of a progress file: the game, its result and the options of its match. */
  private final case class Line(
      number: Int,
      result: GameResult,
      seed: Long,
      games: Int,
      simulations: Int,
      komi: Option[Double]
  )

  private given Decoder[Line] = (cursor: HCursor) =>
    for
      number <- cursor.downField("game").as[Int]
      candidateIsBlack <- cursor.downField("candidate_is_black").as[Boolean]
      candidateWon <- cursor.downField("candidate_won").as[Boolean]
      margin <- cursor.downField("margin").as[Option[Int]]
      seed <- cursor.downField("seed").as[Long]
      games <- cursor.downField("games").as[Int]
      simulations <- cursor.downField("simulations").as[Int]
      komi <- cursor.downField("komi").as[Option[Double]]
      result = GameResult(candidateIsBlack, candidateWon, margin)
    yield Line(number, result, seed, games, simulations, komi)

  private def decode(file: Path, text: String): Try[Line] =
    parse(text).flatMap(_.as[Line]).leftMap(error =>
      IllegalStateException(s"$file has a line that is not a game of a match: $text ($error)")
    ).toTry

  private def ofTheMatch(
      file: Path,
      options: MatchOptions,
      komi: Double,
      line: Line
  ): Try[(Int, GameResult)] =
    val sameKomi = line.komi.fold(options.komi.isEmpty)(_ == komi)
    val expected = (options.seed, options.games, options.simulations)
    if (line.seed, line.games, line.simulations) != expected || !sameKomi then
      val lineKomi = line.komi.fold("the candidate's komi")(komi => s"komi $komi")
      val recorded = describe(line.seed, line.games, line.simulations, lineKomi)
      val wanted = describe(options.seed, options.games, options.simulations, s"komi $komi")
      Failure(IllegalStateException(s"$file is of another match: $recorded, not $wanted"))
    else if line.number < 0 || line.number >= options.games then
      Failure(IllegalStateException(s"$file records game ${line.number} of ${options.games}"))
    else Success(line.number -> line.result)

  private def describe(seed: Long, games: Int, simulations: Int, komi: String): String =
    s"seed $seed, $games games, $simulations simulations, $komi"
