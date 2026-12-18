package go3d.server

import com.typesafe.scalalogging.Logger
import go3d.Color
import go3d.Game
import go3d.GameOver
import go3d.server.aws.S3Client
import go3d.server.given // Circe encoders for SaveGame serialisation
import io.circe.parser._
import io.circe.syntax._

import java.util.NoSuchElementException
import scala.collection.concurrent
import scala.io.Source
import scala.util.{Failure, Success, Try}

object Games:

  // Thread-safe map: multiple games can be updated concurrently
  // Each game uses ConcurrentState for lock-free atomic updates
  private val activeGames = concurrent.TrieMap[String, ConcurrentState[Game]]()
  private val lastActivity = concurrent.TrieMap[String, Long]()
  // games of 0 moves expire after the inactive game timeout divided by this
  private val ZeroMoveTimeoutDivisor: Long = 12
  // set by init, which the server calls at start and the tests again for each save directory
  @SuppressWarnings(Array("org.wartremover.warts.Var"))
  private[go3d] var fileIO: Option[FileIO] = None

  def init(baseDir: String): Try[Unit] =
    FileIO(baseDir).map(io => fileIO = Some(io))

  def checkInitialized(): Try[Unit] =
    if fileIO.isEmpty then Failure(new IllegalStateException("Games not initialized"))
    else Success(())

  /** Get current game state (thread-safe read).
    * Active games are served from memory; archived games are lazy-loaded from disk.
    */
  @SuppressWarnings(Array("org.wartremover.warts.Throw"))
  def apply(gameId: String): Game =
    activeGame(gameId).orElse(archivedGame(gameId)).getOrElse(throw NoSuchElementException(gameId))

  /** The game while it is active; None for an unknown game and once it is archived or deleted. */
  def activeGame(gameId: String): Option[Game] = activeGames.get(gameId).map(_.get())

  private def archivedGame(gameId: String): Option[Game] =
    fileIO.flatMap(io => io.loadArchivedGame(gameId).toOption).map(_.game)

  def loadGames(baseDir: String): Unit =
    // logger declared locally to avoid conflict with slf4j.Logger.ROOT_LOGGER_NAME in TestServer
    val logger = Logger(Games.getClass)
    init(baseDir)
    for saveFile <- fileIO.fold(List())(_.getListOfFiles(".json").sorted) do
      readGame(saveFile) match
        case Success(saveGame) =>
          restoreGame(saveGame)
          logger.debug(s"Loaded ${saveFile.getName}")
        case Failure(e: ReadSaveGameError) => logger.warn(s"${saveFile.getName}: ${e.message}")
        case Failure(e: JsonDecodeError) => logger.warn(s"${saveFile.getName}: ${e.message}")
        case Failure(e) => logger.warn(s"${saveFile.getName}: ${e.getMessage}")
    logger.info(s"${Games.numActiveGames} active games loaded, ${Games.numArchivedGames} archived")

  /** Register a new game with lock-free thread safety.
    */
  def register(boardSize: Int, komi: Double): Try[String] =
    go3d.Game.start(boardSize, komi).map { game =>
      val gameId = IdGenerator.getId
      activeGames.put(gameId, new ConcurrentState(game))
      lastActivity(gameId) = System.currentTimeMillis()
      gameId
    }

  /** Registers a black or white player in the active game `gameId`. An unknown game fails with
    * [[NonexistentGame]] and an archived one with [[GameOver]], and neither registers a player.
    */
  def registerPlayer(gameId: String, color: Color): Try[Unit] =
    if activeGames.contains(gameId) then Players.register(gameId, color)
    else Failure(archivedGame(gameId).fold[Throwable](NonexistentGame(gameId, List()))(GameOver(_)))

  /** Add or update a game (thread-safe).
    * Use this for restoring games from disk or updating after moves.
    */
  def add(gameId: String, game: Game): Unit =
    activeGames.get(gameId) match
      case Some(state) => state.set(game) // Update existing
      case None => activeGames.put(gameId, new ConcurrentState(game)) // Create new
    lastActivity(gameId) = System.currentTimeMillis()
    persist(gameId)

  /** Thread-safe atomic game update using a Try-returning function.
    *
    * Automatically retries if concurrent update occurs.
    * If f returns Failure, propagates immediately without modifying state.
    *
    * @param gameId The game to update
    * @param f Function to transform old game state to Try of new state
    * @return The new game state after successful update, or Failure
    */
  def update(gameId: String)(f: Game => Try[Game]): Try[Game] =
    activeGames(gameId).update(f).map { newGame =>
      lastActivity(gameId) = System.currentTimeMillis()
      persist(gameId)
      newGame
    }

  def contains(gameId: String): Boolean =
    activeGames.contains(gameId) || fileIO.exists(_.archivedExists(gameId))
  def numActiveGames: Int = activeGames.size
  def activeGameIds: Iterable[String] = activeGames.keys
  def numArchivedGames: Int = fileIO.fold(0)(_.getArchivedGames.size)
  def archivedGameIds: Iterable[String] = fileIO.fold(Iterable.empty[String])(_.getArchivedGames)
  def isReady(gameId: String): Boolean = activeGames.contains(gameId) && Players.isReady(gameId)

  /** Remove an active game entirely (no archive). Used for games with too few moves to be worth
    * keeping. Cleans up all in-memory and on-disk state.
    */
  def deleteGame(gameId: String): Unit =
    activeGames.remove(gameId)
    lastActivity.remove(gameId)
    fileIO.foreach(_.deleteGame(gameId))
    Players.unregister(gameId)
    Tokens.unregisterGame(gameId)

  /** Expires the games without activity for longer than `inactiveMs`, and those with 0 moves
    * after a twelfth of it.
    */
  def expireStaleGames(inactiveMs: Long): Unit =
    expireStaleGames(inactiveMs, inactiveMs / ZeroMoveTimeoutDivisor)

  /** Expire games that have had no activity for longer than the given thresholds.
    *
    * Games with 0 moves are deleted after shortInactiveMs (they were never played).
    * Games with moves are archived after inactiveMs.
    */
  def expireStaleGames(inactiveMs: Long, shortInactiveMs: Long): Unit =
    val now = System.currentTimeMillis()
    // a snapshot of the entries: a game deleted meanwhile is checked with its last state
    activeGames.foreach { (gameId, state) =>
      val activity = lastActivity.getOrElse(gameId, now)
      val elapsed = now - activity
      val game = state.get()
      if game.moves.isEmpty && elapsed >= shortInactiveMs then
        Logger(Games.getClass).info(s"Expiring zero-move game $gameId after ${elapsed}ms")
        deleteGame(gameId)
      else if game.moves.nonEmpty && elapsed >= inactiveMs then
        Logger(Games.getClass).info(s"Archiving stale game $gameId after ${elapsed}ms")
        archive(gameId)
    }

  /** Saves the game as it is now, and archives it if it is over.
    *
    * The opponent can move as soon as a move is made, while the move is still being saved, so the
    * saves of two moves can overlap. Overlapping, the save of the earlier move could overwrite the
    * later one, and its write could even mix into the file that the last move archives. So a game
    * is saved by one thread at a time, always as it is then, and no more once it is archived. It
    * is archived when the game that was saved is over: a move made meanwhile saves it again.
    */
  private def persist(gameId: String): Unit =
    withActiveGameLocked(gameId) { state =>
      val game = state.get()
      fileIO.foreach(_.saveGame(gameId, game))
      if game.isOver then archive(gameId)
    }

  /** Runs `body` with the state of the game if it is active, holding the lock of that state, and
    * only while the game is still active once the lock is held.
    */
  private def withActiveGameLocked(gameId: String)(body: ConcurrentState[Game] => Unit): Unit =
    activeGames.get(gameId).foreach { state =>
      state.synchronized {
        if activeGames.get(gameId).exists(_ eq state) then body(state)
      }
    }

  private def archive(gameId: String): Unit =
    withActiveGameLocked(gameId) { state =>
      // logger declared inline to avoid conflict with slf4j.Logger.ROOT_LOGGER_NAME in TestServer
      Logger(Games.getClass).info(s"Archiving $gameId")
      val game = state.get()
      // archive first: removed before that, the game is unknown and its status a 404 meanwhile
      fileIO.foreach(io =>
        Try(io.archiveGame(gameId)).failed.foreach(e =>
          Logger(Games.getClass).warn(s"Failed to archive $gameId on disk: ${e.getMessage}")
        )
      )
      activeGames.remove(gameId)
      lastActivity.remove(gameId)
      S3Client.archiveGame(gameId, SaveGame(game, Players(gameId)).asJson.noSpaces).failed.foreach(
        e => Logger(Games.getClass).warn("Failed to archive " + gameId + " to S3: " + e.getMessage)
      )
      Players.unregister(gameId)
      Tokens.unregisterGame(gameId)
    }

  private[server] def readGame(saveFile: java.io.File): Try[SaveGame] =
    val source = Source.fromFile(saveFile)
    val fileContents = source.getLines().mkString
    source.close()
    decode[SaveGame](fileContents) match
      case Right(saveGame) => Success(saveGame)
      case Left(error) => Failure(ReadSaveGameError(error.getMessage))

  private def restoreGame(saveGame: SaveGame): Unit =
    val gameId = saveGame.players.last._2.gameId
    Players(gameId) = saveGame.players
    add(gameId, saveGame.game)
