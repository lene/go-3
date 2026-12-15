package go3d.engine

import go3d.client.{MoveEngine, SetStrategy}
import go3d.{Game, Move, Pass}

import scala.util.{Random, Try}

/** A side of a game between two players ([[MatchGame]]): it chooses the moves of its colour. */
trait Player:
  /** The move of the player to move in `game`, which is not over; `random` is the game's. */
  def move(game: Game, random: Random): Try[Move | Pass]

/** A generation's search with `simulations` per move, as it plays a match: the first
  * [[SelfPlayGame.openingMoves]] moves are drawn from `random` in proportion to the root visits,
  * without noise, so that the games of a match differ; the later moves are the most visited ones.
  */
final class SearchPlayer(evaluator: Evaluator, simulations: Int) extends Player:
  private val search = Search(evaluator, simulations)

  def move(game: Game, random: Random): Try[Move | Pass] =
    if game.moves.length < SelfPlayGame.openingMoves(game.size) then
      search.selfPlayMove(game, random, sample = true, noise = false).map(_.move)
    else search.move(game)

/** A `SetStrategy` bot as `BotClient` plays it: the possible moves of the game narrowed down by
  * `strategies` in their order, and one of those left drawn uniformly from `random`; a pass when
  * none is left. A strategy that `SetStrategy` does not know fails the move.
  */
final class StrategyPlayer(strategies: Seq[String]) extends Player:
  def move(game: Game, random: Random): Try[Move | Pass] =
    val color = game.moveColor
    // a strategy of its own per move: SetStrategy keeps the thinking times of the moves it chose
    SetStrategy(game.size, strategies.toArray).narrowDown(game.possibleMoves(color), game).map[
      Move | Pass
    ] { possible =>
      if possible.isEmpty then Pass(color)
      else Move(possible(random.nextInt(possible.length)), color)
    }

/** `player` as the move engine of a `BotClient` with `--seed`: its random choices drawn from one
  * generator of `seed`, as a game of a match draws them.
  */
final class SeededEngine(player: Player, seed: Long) extends MoveEngine:
  private val random = Random(seed)

  def move(game: Game): Try[Move | Pass] = player.move(game, random)
