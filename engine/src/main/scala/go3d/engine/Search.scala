package go3d.engine

import go3d.{Color, Empty, Game, Move, Pass, Position}
import go3d.client.{MoveEngine, MoveEngineError}

import scala.annotation.tailrec
import scala.util.{Failure, Random, Success, Try}

/** A PUCT tree search on the Scala `Game` with a fixed number of simulations per move.
  *
  * The priors of a node are the softmax of the network's logits over the actions it offers:
  * every legal stone move (`Game.possibleMoves`), and the pass only by the rule of
  * [[Search.offersPass]]. An early pass looks safe to a search, since a two-pass end below the
  * komi margin is a White win, and self-play would teach it to the policy; `Game` still accepts a
  * pass from any player at any time. An action the search does not offer has no edge and no
  * visits, as an illegal action. A node of a game that is over takes its value from
  * `Game.winner` at the game's komi. Values are for the player to move and are negated one ply
  * up. A simulation follows the child that maximises `Q + c · P · √N / (1 + n)`: `Q` is the mean
  * value of the child (0 while unvisited), `P` its prior, `n` its visits and `N` the visits of
  * the node, whose own evaluation counts as one. The move played is the most visited child of
  * the root. There is no root noise and no temperature in play ([[move]]), only in self-play
  * and in the opening of a match ([[selfPlayMove]]). There is no tree reuse, and a simulation
  * waits for the evaluation of its one leaf: batching is across games, whose searches share a
  * [[BatchingEvaluator]] in self-play and in a match.
  */
final class Search(evaluator: Evaluator, simulations: Int, exploration: Double)
    extends MoveEngine:

  def move(game: Game): Try[Move | Pass] =
    if game.isOver then Failure(gameOver)
    else newNode(game).flatMap(search(_, simulations)).map(mostVisited)

  /** The move of self-play, with the root visits of the search, from which training makes the
    * policy to learn. With `noise`, the root priors are mixed with Dirichlet noise before the
    * simulations ([[Search.NoiseWeight]], α = [[Search.NoiseConcentration]] / the number of
    * actions offered), so that games differ; self-play has it, the opening of a match does not.
    * With `sample` the move is drawn from `random` in proportion to the root visits (temperature
    * 1), else it is the most visited one. The search needs at least one simulation.
    */
  def selfPlayMove(
      game: Game,
      random: Random,
      sample: Boolean,
      noise: Boolean
  ): Try[SelfPlayMove] =
    if game.isOver then Failure(gameOver)
    else
      val root = newNode(game).map(node => if noise then withNoise(node, random) else node)
      root.flatMap(search(_, simulations)).map { root =>
        val move = if sample then sampled(root, random) else mostVisited(root)
        SelfPlayMove(move, rootVisits(root, game.size))
      }

  private def gameOver: MoveEngineError =
    MoveEngineError("the game is over, there is no move to choose")

  /** `root` with the priors of its edges mixed with a Dirichlet sample. */
  private def withNoise(root: Node, random: Random): Node =
    val count = root.edges.length
    val noise = Dirichlet.sample(Search.NoiseConcentration / count, count, random)
    val weight = Search.NoiseWeight
    root.copy(edges = root.edges.zip(noise).map { (edge, eta) =>
      edge.copy(prior = (1 - weight) * edge.prior + weight * eta)
    })

  /** The move of an edge of `root` drawn in proportion to the visits of the edges. */
  private def sampled(root: Node, random: Random): Move | Pass =
    @tailrec
    def pick(index: Int, rest: Int): Move | Pass =
      val edge = root.edges(index)
      if rest < edge.visits || index == root.edges.length - 1 then edge.move
      else pick(index + 1, rest - edge.visits)
    val total = root.edges.map(_.visits).sum
    if total == 0 then mostVisited(root) else pick(0, random.nextInt(total))

  /** The visits of the edges of `root` in a game of `size` that have any, by ascending action. An
    * illegal action has no edge, so it is never among them.
    */
  private def rootVisits(root: Node, size: Int): Vector[ActionVisits] =
    root.edges.filter(_.visits > 0)
      .map(edge => ActionVisits(Encoding.action(edge.move, size), edge.visits))
      .sortBy(_.action)

  /** The move of the most visited edge of `root`; a tie goes to the higher mean value. */
  private def mostVisited(root: Node): Move | Pass =
    import scala.math.Ordering.Double.TotalOrdering
    root.edges.maxBy(edge => (edge.visits, edge.meanValue)).move

  @tailrec
  private def search(root: Node, remaining: Int): Try[Node] =
    if remaining <= 0 then Success(root)
    else
      simulate(root) match
        case Success((next, _)) => search(next, remaining - 1)
        case Failure(error) => Failure(error)

  /** One simulation from `node`: the node with the simulation added, and its value for the
    * player to move at `node`.
    */
  private def simulate(node: Node): Try[(Node, Double)] =
    if node.isTerminal then Success((node.copy(visits = node.visits + 1), node.value))
    else
      val index = select(node)
      val edge = node.edges(index)
      val reached = edge.child.fold(
        node.game.makeMove(edge.move).flatMap(newNode).map(child => (child, child.value))
      )(simulate)
      reached.map { (child, childValue) =>
        val value = -childValue
        val visited =
          edge.copy(visits = edge.visits + 1, valueSum = edge.valueSum + value, child = Some(child))
        (node.copy(edges = node.edges.updated(index, visited), visits = node.visits + 1), value)
      }

  private def select(node: Node): Int =
    val exploring = exploration * math.sqrt(node.visits.toDouble)
    node.edges.indices.maxBy { index =>
      val edge = node.edges(index)
      edge.meanValue + exploring * edge.prior / (1 + edge.visits)
    }

  /** The node of `game`, counted as visited once by its evaluation. */
  private def newNode(game: Game): Try[Node] =
    game.winner match
      case Some(winner) =>
        Success(Node(game, if winner == game.moveColor then 1.0 else -1.0, Vector(), 1))
      case None =>
        evaluator.evaluate(game).map(evaluation =>
          Node(game, evaluation.value, edges(game, evaluation.logits), 1)
        )

  /** An edge for every action that the search offers in `game`, with the softmax of its logit as
    * prior.
    */
  private def edges(game: Game, logits: IndexedSeq[Float]): Vector[Edge] =
    val color = game.moveColor
    val stones = game.possibleMoves(color).toVector
    val pass = if Search.offersPass(game, stones) then Vector(Pass(color)) else Vector()
    val actions: Vector[Move | Pass] = stones.map(Move(_, color)) ++ pass
    val actionLogits = actions.map(action => logits(Encoding.action(action, game.size)).toDouble)
    val maxLogit = actionLogits.max
    val weights = actionLogits.map(logit => math.exp(logit - maxLogit))
    val total = weights.sum
    actions.zip(weights).map((action, weight) => Edge(action, weight / total, 0, 0.0, None))

object Search:
  /** The exploration constant `c` of PUCT. */
  val Exploration: Double = 1.5

  /** The weight ε of the Dirichlet noise in the root priors of self-play. */
  val NoiseWeight: Double = 0.25

  /** α times the number of actions of the root for the Dirichlet noise of self-play: α = 10 / n.
    */
  val NoiseConcentration: Double = 10.0

  def apply(evaluator: Evaluator, simulations: Int): Search =
    new Search(evaluator, simulations, Exploration)

  /** Whether the search offers the player to move in `game` a pass, given its legal stone moves
    * `stones`: in reply to the opponent's pass, so that it can end a game it is winning, and else
    * only when every stone move fills one of its own single-point eyes (which holds when there is
    * no legal stone move at all).
    */
  private[engine] def offersPass(game: Game, stones: Seq[Position]): Boolean =
    game.moves.lastOption match
      case Some(_: Pass) => true
      case _ => stones.forall(isOwnEye(game, _, game.moveColor))

  /** Whether `position` is a single-point eye of `color`: empty, with only stones of `color` as
    * neighbours.
    */
  private def isOwnEye(game: Game, position: Position, color: Color): Boolean =
    game.at(position) == Empty && game.goban.neighbors(position).forall(game.at(_) == color)

/** A move of self-play and the root visits of the search that chose it: every action with a
  * visit, by ascending action. The visits add up to the simulations of the search, since each
  * simulation follows one edge of the root; the policy to learn is each action's share of them.
  */
final case class SelfPlayMove(move: Move | Pass, visits: Vector[ActionVisits])

/** The `visits` of `action`, in the action order of [[Encoding]], at the root of a search. */
final case class ActionVisits(action: Int, visits: Int)

/** A position of the search tree. `value` is its evaluation for the player to move: the
  * network's, or the result of a game that is over. A node of a game that is over has no edges.
  */
private final case class Node(game: Game, value: Double, edges: Vector[Edge], visits: Int):
  def isTerminal: Boolean = edges.isEmpty

/** A move from a node: its prior, its visits and the sum of their values for the player who
  * makes the move, and the node it leads to once visited.
  */
private final case class Edge(
    move: Move | Pass,
    prior: Double,
    visits: Int,
    valueSum: Double,
    child: Option[Node]
):
  def meanValue: Double = if visits == 0 then 0.0 else valueSum / visits
