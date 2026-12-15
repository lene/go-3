package go3d.engine

import cats.syntax.all.*
import io.circe.Json

import java.nio.charset.StandardCharsets
import java.nio.file.{Files, Path, StandardOpenOption}
import scala.util.Try

/** A file of one JSON object per line: the match log, the test log, a match's progress. */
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
