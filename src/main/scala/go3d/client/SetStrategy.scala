package go3d.client

import go3d.Color
import go3d.Game
import go3d.Move
import go3d.Position

import scala.annotation.tailrec
import scala.collection.parallel.CollectionConverters._
import scala.util.{Failure, Random, Success, Try}

object SetStrategy:
  /** The strategies that [[SetStrategy.narrowDown]] knows. */
  val Names: Seq[String] = Seq(
    "random",
    "closestToCenter",
    "onStarPoints",
    "closestToStarPoints",
    "maximizeOwnLiberties",
    "minimizeOpponentLiberties",
    "maximizeDistance",
    "prioritiseCapture"
  )

  /** A `maxThinkingTimeMs` that does not limit the thinking time. */
  val NoThinkingTimeLimit: Int = 0

  /** The strategies `strategies` without a limit on the thinking time. */
  def apply(gameSize: Int, strategies: Array[String]): SetStrategy =
    new SetStrategy(gameSize, strategies, NoThinkingTimeLimit)

  def create(
      gameSize: Int,
      strategies: Array[String],
      maxThinkingTimeMs: Int,
      parallel: Boolean
  ): SetStrategy =
    if parallel then ParallelSetStrategy(gameSize, strategies, maxThinkingTimeMs)
    else SetStrategy(gameSize, strategies, maxThinkingTimeMs)

case class SetStrategy(gameSize: Int, strategies: Array[String], maxThinkingTimeMs: Int):

  private val thinkingTimeLimiter = ThinkingTimeLimiter(maxThinkingTimeMs)

  def narrowDown(possible: Seq[Position], game: Game): Try[Seq[Position]] =
    @tailrec
    def iterateThroughStrategies(
        possible: Seq[Position],
        game: Game,
        strategies: Array[String]
    ): Try[Seq[Position]] =
      if strategies.isEmpty || possible.isEmpty then Success(possible)
      else
        strategies.head match
          case "random" => iterateThroughStrategies(possible, game, strategies.tail)
          case "closestToCenter" =>
            iterateThroughStrategies(closestToCenter(possible), game, strategies.tail)
          case "onStarPoints" =>
            iterateThroughStrategies(onStarPoints(possible), game, strategies.tail)
          case "closestToStarPoints" =>
            iterateThroughStrategies(closestToStarPoints(possible), game, strategies.tail)
          case "maximizeOwnLiberties" =>
            iterateThroughStrategies(maximizeOwnLiberties(possible, game), game, strategies.tail)
          case "minimizeOpponentLiberties" => iterateThroughStrategies(
              minimizeOpponentLiberties(possible, game),
              game,
              strategies.tail
            )
          case "maximizeDistance" =>
            iterateThroughStrategies(maximizeDistance(possible, game), game, strategies.tail)
          case "prioritiseCapture" =>
            iterateThroughStrategies(prioritiseCapture(possible, game), game, strategies.tail)
          case s => Failure(IllegalArgumentException(s"narrowDown(): $s not implemented"))

    val subset = thinkingTimeLimiter.subsetToSatisfyMaxThinkingTime(possible)
    thinkingTimeLimiter.recordThinkingTime(iterateThroughStrategies(subset, game, strategies))

  /** A bot's move: one of `possible` that the strategies keep, drawn uniformly from `random`; None,
    * a pass, when none is left.
    */
  def choose(possible: Seq[Position], game: Game, random: Random): Try[Option[Position]] =
    narrowDown(possible, game).map(kept =>
      Option.when(kept.nonEmpty)(kept(random.nextInt(kept.length)))
    )

  def closestToCenter(possible: Seq[Position]): Seq[Position] =
    val center = Position(gameSize / 2 + 1, gameSize / 2 + 1, gameSize / 2 + 1)
    bestBy(possible, p => (center - p).abs)

  def onStarPoints(possible: Seq[Position]): Seq[Position] =
    val possibleSet = possible.toSet
    val firstMatchingSetOfStarpoints: Set[Position] = StarPoints(gameSize).asSetsByPriority.find(
      _.intersect(possibleSet).nonEmpty // find first set of star points intersecting with possible
    ).getOrElse(possibleSet) // if no set of star points found, leave possible unchanged
    firstMatchingSetOfStarpoints.intersect(possibleSet).toSeq

  def closestToStarPoints(possible: Seq[Position]): Seq[Position] =
    if StarPoints(gameSize).all.toSet.intersect(possible.toSet).nonEmpty
    then onStarPoints(possible)
    else bestBy(possible, minDistanceToPointList(_, StarPoints(gameSize).all))

  def maximizeOwnLiberties(possible: Seq[Position], game: Game): Seq[Position] =
    val color = game.moveColor
    bestBy(possible, p => -game.setStone(Move(p, color)).totalNumLiberties(color))

  def minimizeOpponentLiberties(possible: Seq[Position], game: Game): Seq[Position] =
    val color = game.moveColor
    val possibleMoves = game.getFreeNeighbors(!color).intersect(possible.toSet)
    if possibleMoves.isEmpty
    then possible.toSet.intersect(StarPoints(gameSize).all.toSet).toList
    else bestBy(possibleMoves.toList, p => game.setStone(Move(p, color)).totalNumLiberties(!color))

  def maximizeDistance(possible: Seq[Position], game: Game): Seq[Position] =
    val opponentStones = game.getStones(!game.moveColor)
    if opponentStones.isEmpty
    then possible.toSet.intersect(StarPoints(gameSize).all.toSet).toList
    else bestBy(possible, -minDistanceToPointList(_, opponentStones))

  def prioritiseCapture(possible: Seq[Position], game: Game): Seq[Position] =
    val color = game.moveColor
    val opponentStones = game.getStones(!color)
    if opponentStones.isEmpty
    then possible.toSet.intersect(StarPoints(gameSize).all.toSet).toList
    else
      val opponentNeighbors = game.getFreeNeighbors(!color)
      val possibleMoves = possible.toSet.intersect(opponentNeighbors).toList
      val toUse = if possibleMoves.isEmpty then possible else possibleMoves
      // a candidate is a stone of `color`, so the opponent's stones stay those of `game`
      bestBy(toUse, p => minLiberties(game.setStone(Move(p, color)), !color, opponentStones))

  def bestBy[A](values: Seq[A], metric: A => Int): Seq[A] =
    values.groupBy(metric).minBy(_._1)._2

class ParallelSetStrategy(gameSize: Int, strategies: Array[String], maxThinkingTimeMs: Int)
    extends SetStrategy(gameSize, strategies, maxThinkingTimeMs):
  def this(gameSize: Int, strategies: Array[String]) =
    this(gameSize, strategies, SetStrategy.NoThinkingTimeLimit)

  override def bestBy[A](values: Seq[A], metric: A => Int): Seq[A] =
    values.par.groupBy(metric).minBy(_._1)._2.seq

def minBy[A](values: Seq[A], metric: A => Int): Int = values.map(metric).min

def minDistanceToPointList(local: Position, remotes: Seq[Position]): Int =
  remotes.map(p => (p - local).abs).min

/** The fewest liberties of the groups of `color` at `stones`, the points where `color` played. */
def minLiberties(game: Game, color: Color, stones: Seq[Position]): Int =
  val areas = game.areasOf(color, stones)
  if areas.isEmpty then Int.MaxValue
  else minBy(areas.toList, game.liberties(color, _))
