package go3d.engine

import go3d.{Black, Game}

import scala.annotation.tailrec
import scala.util.{Failure, Random, Success, Try}

/** A game between two players: of a promotion match ([[Match]]), two evaluators, each with a
  * search of its own; of a test match ([[Versus]]), a generation and a bot or another generation.
  */
object MatchGame:
  /** `black` and `white` play from `start` until the game is over, each the moves of its colour
    * with `simulations` per move, as a [[SearchPlayer]]: the opening is sampled so that the games
    * of a match differ. The same `seed` gives the same game when the evaluators give the same
    * evaluations.
    */
  def play(
      black: Evaluator,
      white: Evaluator,
      start: Game,
      simulations: Int,
      seed: Long
  ): Try[Game] =
    play(SearchPlayer(black, simulations), SearchPlayer(white, simulations), start, seed)

  /** `black` and `white` play from `start` until the game is over, each the moves of its colour,
    * both drawing from one random generator of `seed`.
    */
  def play(black: Player, white: Player, start: Game, seed: Long): Try[Game] =
    val random = Random(seed)

    @tailrec
    def playOut(game: Game): Try[Game] =
      if game.isOver then Success(game)
      else
        val player = if game.moveColor == Black then black else white
        player.move(game, random).flatMap(game.makeMove) match
          case Success(next) => playOut(next)
          case Failure(error) => Failure(error)

    playOut(start)
