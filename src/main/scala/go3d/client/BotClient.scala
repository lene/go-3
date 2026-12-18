package go3d.client

import com.typesafe.scalalogging.LazyLogging
import go3d.Game
import go3d.Move
import go3d.Pass
import go3d.Position
import go3d.server.IdGenerator
import go3d.server.StatusResponse
import org.http4s.Status
import org.rogach.scallop._
import org.rogach.scallop.exceptions.RequiredOptionNotFound
import requests.RequestFailedException

import java.security.SecureRandom
import java.util.NoSuchElementException
import scala.annotation.tailrec
import scala.util.{Failure, Random, Success, Try}

class BotClientCLIConf(arguments: Seq[String]) extends ScallopConf(arguments):
  val size = opt[Int](required = false)
  val color = opt[String](required = false)
  val gameId = opt[String](required = false, validate = IdGenerator.isValidId)
  val token = opt[String](required = false)
  val url = opt[String](required = false)
  val server = opt[String](required = false)
  val port = opt[Int](required = false)
  val strategy = opt[String](required = false)
  val maxThinkingTimeMs = opt[Int](required = false, default = Some(0))
  val parallel = opt[Boolean](required = false, default = Some(false))
  val pollIntervalMs = opt[Int](required = false, default = Some(10))
  val modelStore = opt[String](required = false, default = Some(BotClient.DefaultModelStore))
  val simulations =
    opt[Int](required = false, default = Some(BotClient.DefaultSimulations), validate = _ > 0)
  val seed = opt[Long](required = false)
  requireOne(size, gameId)
  mutuallyExclusive(url, server)
  mutuallyExclusive(url, port)
  dependsOnAll(size, List(color))
  dependsOnAll(token, List(gameId))
  verify()

  @SuppressWarnings(Array("org.wartremover.warts.Throw"))
  override def onError(e: Throwable): Unit = e match {
    case RequiredOptionNotFound(optionName) => throw NoSuchElementException(optionName)
    case other => throw other
  }

/** Picks the next move from the current status: the position of a stone, or None to pass. */
type MoveChoice = StatusResponse => Try[Option[Position]]

object BotClient extends Client with LazyLogging:

  val DefaultModelStore: String = "models"
  val DefaultSimulations: Int = 800
  // consecutive failed requests the bot retries before it gives up, one poll interval apart
  private val MaxFailedRequests: Int = 100

  // set from --poll-interval-ms, like the other options kept in this object
  @SuppressWarnings(Array("org.wartremover.warts.Var"))
  private[client] var pollIntervalMs: Int = 10
  // the time of each move so far, for the average in the log; the tests reset it
  @SuppressWarnings(Array("org.wartremover.warts.Var"))
  private[client] var executionTimes: List[Long] = List()
  // set from --seed, like the other options kept in this object: a seeded bot plays the same
  // game against the same moves, as the test matches of the training dashboard need
  @SuppressWarnings(Array("org.wartremover.warts.Var"))
  private[client] var random: Random = Random(SecureRandom())
  // set from --strategy, like the other options kept in this object
  @SuppressWarnings(Array("org.wartremover.warts.Var"))
  private[client] var strategies: Array[String] = Array()
  // set from --max-thinking-time-ms, like the other options kept in this object
  @SuppressWarnings(Array("org.wartremover.warts.Var"))
  private var maxThinkingTimeMs: Int = 0
  // set from --parallel, like the other options kept in this object
  @SuppressWarnings(Array("org.wartremover.warts.Var"))
  private var parallel: Boolean = false
  // set from --model-store and --simulations, like the other options kept in this object
  @SuppressWarnings(Array("org.wartremover.warts.Var"))
  private[client] var engineSettings: MoveEngineSettings =
    MoveEngineSettings(DefaultModelStore, DefaultSimulations)

  /// sbt "runMain go3d.client.BotClient --server $SERVER --port #### --size ## --color [b|w]"
  /// sbt "runMain go3d.client.BotClient --server $SERVER --port #### --game-id XXXXXX
  ///   --color [b|w]"
  /// sbt "runMain go3d.client.BotClient --server $SERVER --port #### --game-id XXXXXX
  ///   --token XXXXX"
  /// --url https://... replaces --server and --port, e.g. for the API Gateway of the Lambda server;
  /// --poll-interval-ms sets how often to poll while waiting for the opponent (default 10)
  /// --strategy is a comma-separated list of:
  ///   closestToCenter|closestToStarPoints|maximizeOwnLiberties|minimizeOpponentLiberties
  /// or a move engine on its own, e.g. model:3 for generation 3 of the AlphaZero engine, which
  /// needs the engine on the classpath: sbt "engine/runMain go3d.client.BotClient ..."
  /// --model-store is the directory of the model generations (default models) or s3://<bucket>,
  /// --simulations the search simulations per move (default 800)
  /// --seed N draws the moves of the strategies from a generator of seed N, and a model samples its
  /// opening moves from the root visits with it, as in a match (default: unseeded, a model plays
  /// its most visited moves)

  /// A game that ends without an error exits with code 0, as one that ends on a move does.
  override def main(args: Array[String]): Unit =
    super.main(args)
    exit(0)

  /// The move choice is made once, from the first status, before waiting for the opponent, so
  /// that a strategy that cannot play fails at once and a model is loaded only once.
  def mainLoop(client: BaseClient): Try[Unit] =
    logger.info(connectionLine(client))
    for
      status <- client.status
      choice <- moveChoice(status.game)
      ready <- pollFrom(client, status)
      played <- playMoves(client, Some(ready), choice)
    yield played

  /// The line the bot starts its log with: the server, the game and the start of the token.
  private[client] def connectionLine(client: BaseClient): String =
    val token = client.token.fold("")(Redacted.token)
    s"server: ${client.serverURL} game: ${client.id} token: $token"

  /// The move choice of the --strategy options for `game`: a move engine, or the heuristics.
  private[client] def moveChoice(game: Game): Try[MoveChoice] =
    strategies.find(MoveEngine.isEngineStrategy) match
      case Some(strategy) if strategies.length == 1 =>
        MoveEngine.create(strategy, engineSettings, game).map(engineChoice)
      case Some(strategy) =>
        Failure(MoveEngineError(s"$strategy cannot be combined with other strategies"))
      case None => Success(heuristicChoice(heuristicStrategy(game.size)))

  /// The heuristics of the --strategy options, parallel with --parallel; None without any.
  private[client] def heuristicStrategy(gameSize: Int): Option[SetStrategy] =
    Option.when(strategies.nonEmpty)(
      SetStrategy.create(gameSize, strategies, maxThinkingTimeMs, parallel)
    )

  /// A random one of the server's possible moves that `strategy` keeps, or a pass if none is left.
  private[client] def heuristicChoice(strategy: Option[SetStrategy]): MoveChoice =
    status =>
      strategy.getOrElse(SetStrategy(status.game.size, Array.empty)).choose(
        status.moves,
        status.game,
        random
      )

  /// The move that `engine` chooses in the game of the status.
  private[client] def engineChoice(engine: MoveEngine): MoveChoice =
    status =>
      engine.move(status.game).map {
        case move: Move => Some(move.position)
        case _: Pass => None
      }

  /// Plays until the game is over. `readyStatus` is a status already known to be ready, so the
  /// first move does not have to poll the server again. Every move is chosen from the game of
  /// the status that is ready, which has the opponent's last move.
  private[client] def playMoves(
      client: BaseClient,
      readyStatus: Option[StatusResponse],
      choice: MoveChoice
  ): Try[Unit] = playFrom(client, readyStatus, choice, 0)

  /// A failed request is retried every poll interval, up to `MaxFailedRequests` times in a row:
  /// a game that has just ended is briefly unknown to the server while it is archived.
  @tailrec
  private def playFrom(
      client: BaseClient,
      readyStatus: Option[StatusResponse],
      choice: MoveChoice,
      failedRequests: Int
  ): Try[Unit] =
    val startTime = System.currentTimeMillis()
    val result = readyStatus.fold(waitUntilReady(client))(Success(_))
      .flatMap { status =>
        logger.info(s"Move: ${status.game.moves.length} ${executionTimeString}")
        // a server may report a game that is over as ready, e.g. the Lambda's status
        if status.over then Success(true) else makeOneMove(client, status, choice)
      }
      .recoverWith { case _: InterruptedException => exit(1); Success(true) }
    executionTimes = executionTimes.appended(System.currentTimeMillis() - startTime)
    result match
      case Success(over) =>
        if !over then playFrom(client, None, choice, 0)
        else Success(client.status.foreach(status => logger.info(s"${status.game}")))
      case Failure(e: RequestFailedException) if e.response.statusCode == Status.Gone.code =>
        logger.warn(e.message)
        exit(0)
        Success(())
      case Failure(e: RequestFailedException) if failedRequests < MaxFailedRequests =>
        logger.warn(e.message)
        Thread.sleep(pollIntervalMs)
        playFrom(client, None, choice, failedRequests + 1)
      case Failure(e) => Failure(e)

  /// Sends the move that `choice` picks for `status`. A move that ends the game exits, so the
  /// result is false: the game goes on.
  private[client] def makeOneMove(
      client: BaseClient,
      status: StatusResponse,
      choice: MoveChoice
  ): Try[Boolean] =
    choice(status).flatMap { position =>
      position.fold(client.pass)(p => client.set(p.x, p.y, p.z)).map { newStatus =>
        if newStatus.over then
          logger.info(s"Game over: ${newStatus.game}")
          exit(0)
        // a single pass does not end the game; keep playing until the opponent passes too
        false
      }
    }

  def executionTimeString: String =
    if executionTimes.isEmpty then ""
    else
      val last = executionTimes.last
      val avg = executionTimes.sum / executionTimes.length
      s"(${last}ms last/${avg}ms avg)  "

  def parseArgs(args: Array[String]): Try[BaseClient] =
    Try(new BotClientCLIConf(args.toList)).flatMap { conf =>
      strategies = conf.strategy.toOption.fold(Array.empty[String])(_.split(','))
      maxThinkingTimeMs = conf.maxThinkingTimeMs()
      parallel = conf.parallel()
      pollIntervalMs = conf.pollIntervalMs()
      engineSettings =
        MoveEngineSettings(conf.modelStore(), conf.simulations(), conf.seed.toOption)
      random = conf.seed.toOption.fold(Random(SecureRandom()))(Random(_))
      Client.serverUrl(conf.url.toOption, conf.server.toOption, conf.port.toOption)
        .flatMap(connect(conf, _))
    }

  private def connect(conf: BotClientCLIConf, serverURL: String): Try[BaseClient] =
    if conf.size.isSupplied then
      colorFromString(conf.color())
        .flatMap(color => BaseClient.create(serverURL, conf.size(), color))
    else if conf.gameId.isSupplied then
      if conf.token.isSupplied then
        val playerColor =
          if conf.token().nonEmpty then getPlayerColor(serverURL, conf.gameId(), conf.token())
          else None
        Success(BaseClient(serverURL, conf.gameId(), conf.token.toOption, playerColor))
      else
        colorFromString(conf.color())
          .flatMap(color => BaseClient.register(serverURL, conf.gameId(), color))
    else Failure(RuntimeException("Must provide either size or gameId"))

  def waitUntilReady(client: BaseClient): Try[StatusResponse] =
    client.status.flatMap(pollFrom(client, _))

  /// Polls from `status` until the game is ready for `client`, exiting if it is over meanwhile.
  private def pollFrom(client: BaseClient, status: StatusResponse): Try[StatusResponse] =
    pollUntilReady(client, status, pollIntervalMs, exitIfOver)

  private def exitIfOver(status: StatusResponse): Unit =
    if status.over then
      logger.info(s"Game over: ${status.game}")
      exit(0)
