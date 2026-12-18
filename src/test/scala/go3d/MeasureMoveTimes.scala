package go3d

import go3d.server.*
import io.circe.parser.decode
import scala.io.Source
import org.scalatest.TryValues.*

/** Measure the time taken for each move in a saved game to identify slow moves.
  *
  * Usage:
  *   sbt "Test/runMain go3d.MeasureMoveTimes <json-file> [threshold-ms]"
  *
  * Examples:
  *   sbt "Test/runMain go3d.MeasureMoveTimes src/test/resources/data/gNoDpK.json"
  *   sbt "Test/runMain go3d.MeasureMoveTimes src/test/resources/data/gNoDpK.json 100"
  */
object MeasureMoveTimes:

  def main(args: Array[String]): Unit =
    if args.length < 1 then
      System.err.println("Usage: MeasureMoveTimes <json-file> [threshold-ms]")
      System.err.println("  json-file: Path to saved game JSON file")
      System.err.println(
        "  threshold-ms: Optional - only show moves slower than this (default: 50ms)"
      )
      sys.exit(1)

    val jsonFile = args(0)
    val thresholdMs = if args.length >= 2 then args(1).toInt else 50

    val source = Source.fromFile(jsonFile)
    val jsonContent = try source.mkString
    finally source.close()
    val saveGameResult = decode[go3d.server.SaveGame](jsonContent)

    val saveGame = saveGameResult.fold(
      e => { System.err.println(s"Failed to decode JSON: $e"); sys.exit(1) },
      identity
    )
    val totalMoves = saveGame.game.moves.length

    println(s"Analyzing move times from $jsonFile")
    println(s"Board size: ${saveGame.game.size}")
    println(s"Total moves: $totalMoves")
    println(s"Threshold: ${thresholdMs}ms")
    println("=" * 80)

    val start = (Game.start(saveGame.game.size).success.value, Vector.empty[Long])
    val moves = saveGame.game.moves.zipWithIndex
    val (replayed, durations) = moves.foldLeft(start) {
      case ((game, times), (moveOrPass, index)) =>
        val startTime = System.nanoTime()

        try
          val next = game.makeMove(moveOrPass).success.value

          val endTime = System.nanoTime()
          val durationMs = (endTime - startTime) / 1_000_000

          if durationMs >= thresholdMs then
            val captureInfo = if next.lastCapture.nonEmpty then
              s" (captured ${next.lastCapture.length} stones)"
            else ""
            val line = String.format(
              "Move %3d: %s - %5d ms%s",
              Int.box(index),
              moveOrPass.toString,
              Long.box(durationMs),
              captureInfo
            )
            println(line)
          (next, times :+ durationMs)
        catch
          case e: Exception =>
            println(s"\nERROR at move $index: ${e.getClass.getSimpleName}: ${e.getMessage}")
            println(s"Move: $moveOrPass")
            sys.exit(1)
    }
    val totalTime = durations.sum
    val slowMoves = durations.count(_ >= thresholdMs)
    val average = Double.box(totalTime.toDouble / totalMoves)

    println(s"\n${"=" * 80}")
    println(String.format("Total time: %dms (avg %.2fms per move)", Long.box(totalTime), average))
    println(s"Slow moves (>= ${thresholdMs}ms): $slowMoves")
    println(s"Final score: ${replayed.score}")
