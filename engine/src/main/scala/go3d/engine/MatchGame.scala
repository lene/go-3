package go3d.engine

import go3d.{Black, Game, Move, Pass, White}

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

  /** Game `number` of a match between `player` and `opponent` from `start` with `seed`: the
    * player is Black in the even games, so that each side is Black in half of them.
    */
  def playAlternating(
      number: Int,
      player: Player,
      opponent: Player,
      start: Game,
      seed: Long
  ): Try[GameResult] =
    playAlternating(number, player, opponent, start, seed, _ => Success(()))

  /** [[playAlternating]], where `save` gets each move that was played: a move that it fails to
    * save fails the game.
    */
  def playAlternating(
      number: Int,
      player: Player,
      opponent: Player,
      start: Game,
      seed: Long,
      save: (Move | Pass) => Try[Unit]
  ): Try[GameResult] =
    val playerIsBlack = number % 2 == 0
    val (black, white) = if playerIsBlack then (player, opponent) else (opponent, player)
    val playerColor = if playerIsBlack then Black else White
    play(black, white, start, seed, save).map { game =>
      val margin = game.score(Black) - game.score(White)
      GameResult(playerIsBlack, game.winner.contains(playerColor), Some(margin))
    }

  /** `black` and `white` play from `start` until the game is over, each the moves of its colour,
    * both drawing from one random generator of `seed`.
    */
  def play(black: Player, white: Player, start: Game, seed: Long): Try[Game] =
    play(black, white, start, seed, _ => Success(()))

  private def play(
      black: Player,
      white: Player,
      start: Game,
      seed: Long,
      save: (Move | Pass) => Try[Unit]
  ): Try[Game] =
    val random = Random(seed)

    @tailrec
    def playOut(game: Game): Try[Game] =
      if game.isOver then Success(game)
      else
        val player = if game.moveColor == Black then black else white
        player.move(game, random).flatMap(move =>
          game.makeMove(move).flatMap(next => save(move).map(_ => next))
        ) match
          case Success(next) => playOut(next)
          case Failure(error) => Failure(error)

    playOut(start)
