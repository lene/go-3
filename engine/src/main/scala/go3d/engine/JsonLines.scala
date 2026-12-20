package go3d.engine

import cats.syntax.all.*
import io.circe.Json

import java.nio.charset.StandardCharsets
import java.nio.file.{Files, Path, StandardCopyOption, StandardOpenOption}
import scala.util.{Success, Try}

/** A file of one JSON object per line: the match log, the test log, a match's progress, the moves
  * of an unfinished game.
  */
object JsonLines:
  /** The file `fileName` of size `size` in the model store `store`. */
  def path(store: Path, size: Int, fileName: String): Path =
    store.resolve(size.toString).resolve(fileName)

  /** Appends `line` to the file at `path`, creating it and its directory. */
  def append(path: Path, line: Json): Try[Unit] =
    Try(Files.createDirectories(path.getParent)).flatMap(_ =>
      Try(Files.writeString(
        path,
        s"${line.noSpaces}\n",
        StandardCharsets.UTF_8,
        StandardOpenOption.CREATE,
        StandardOpenOption.APPEND
      )).void
    )

  /** The lines of `file` that have their line end. A last line without it, from a run that was
    * killed or a copy taken while it was written, is cut off in the file too, so that the next
    * [[append]] starts a line.
    */
  def complete(file: Path): Try[List[String]] =
    for
      text <- Try(Files.readString(file, StandardCharsets.UTF_8))
      whole = text.substring(0, text.lastIndexOf('\n') + 1)
      _ <- if whole == text then Success(()) else replace(file, whole)
    yield whole.linesIterator.toList

  /** Replaces `file` with `text`, through a hidden file next to it that the state mirror skips. */
  def replace(file: Path, text: String): Try[Unit] =
    val partial = file.resolveSibling(s".${file.getFileName}.tmp")
    Try {
      Files.writeString(partial, text, StandardCharsets.UTF_8)
      Files.move(partial, file, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    }.void
