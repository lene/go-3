package go3d.engine

import go3d.{Black, Game, Move, Pass, Position, White}
import go3d.client.MoveEngineError
import go3d.Empty
import go3d.Goban
import org.junit.jupiter.api.{Assertions, Test}
import org.scalatest.TryValues.*

import scala.util.{Random, Success}

class TestSearch:

  private val uniform = FakeEvaluator(Map(), 0.0)

  /** Black to move on size 3 after White passed, with 2 Black stones and 1 White one. */
  private def afterWhitePassed(komi: Double): Game =
    played(3, komi, Move(1, 1, 1, Black), Move(2, 2, 2, White), Move(3, 3, 3, Black), Pass(White))

  @Test def testPlaysTheMoveThatWinsAtOnce(): Unit =
    // passing ends the game, and Black wins 2 to 1.5
    Assertions.assertEquals(
      Pass(Black),
      Search(uniform, 50).move(afterWhitePassed(0.5)).success.value
    )

  @Test def testAvoidsTheMoveThatLosesAtOnce(): Unit =
    // passing ends the game, and White wins 3.5 to 2
    val move = Search(uniform, 50).move(afterWhitePassed(2.5)).success.value
    Assertions.assertNotEquals(Pass(Black), move)

  @Test def testPassesWhenOnlyPassIsLegal(): Unit =
    // every empty point is an eye of the White group, so a Black stone there is suicide
    val eyes = Set((1, 1, 1), (3, 3, 3))
    val goban = Goban.tabulate(3)((x, y, z) => if eyes((x, y, z)) then Empty else White)
    val moves = Array[Move | Pass](Pass(Black), Move(2, 2, 2, White))
    val game = Game(3, goban.success.value, moves, Map(), 0.5)
    Assertions.assertEquals(List(), game.possibleMoves(Black))
    Assertions.assertEquals(Pass(Black), Search(uniform, 10).move(game).success.value)

  /** Black to move on size 3, all Black but for its two single-point eyes (1,1,1) and (3,3,3),
    * after a White stone move: each Black stone fills an eye, and White has no legal move.
    */
  private val twoEyes: Game =
    val eyes = Set((1, 1, 1), (3, 3, 3))
    val goban = Goban.tabulate(3)((x, y, z) => if eyes((x, y, z)) then Empty else Black)
    // a synthetic history: two moves, so Black is to move, and no pass before
    val moves = Array[Move | Pass](Move(2, 2, 2, Black), Move(1, 1, 1, White))
    Game(3, goban.success.value, moves, Map(), 0.5)

  /** Prefers the pass, so a search that offers it plays it. */
  private def passing(size: Int) = FakeEvaluator(Map(Encoding.passAction(size) -> 10f), 0.0)

  @Test def testOffersNoPassWhileAStoneMoveFillsNoOwnEye(): Unit =
    val game = played(3, 0.5, Move(1, 1, 1, Black), Move(2, 2, 2, White))
    val stones = game.possibleMoves(Black)
    Assertions.assertFalse(Search.offersPass(game, stones))
    Assertions.assertNotEquals(Pass(Black), Search(passing(3), 50).move(game).success.value)

  @Test def testEarlySelfPlayGivesThePassNoShare(): Unit =
    val start = Game.start(5).success.value
    (1 to 5).foreach { seed =>
      val choice =
        Search(passing(5), 30).selfPlayMove(start, Random(seed), sample = true, noise = true)
          .success.value
      Assertions.assertNotEquals(Pass(Black), choice.move)
      Assertions.assertFalse(choice.visits.exists(_.action == Encoding.passAction(5)))
      Assertions.assertEquals(30, choice.visits.map(_.visits).sum)
    }

  @Test def testOffersThePassWhenEveryStoneMoveFillsAnOwnEye(): Unit =
    Assertions.assertEquals(
      Set(Position(1, 1, 1), Position(3, 3, 3)),
      twoEyes.possibleMoves(Black).toSet
    )
    Assertions.assertTrue(Search.offersPass(twoEyes, twoEyes.possibleMoves(Black)))
    // filling an eye lets White capture the group in the other one, so Black passes
    Assertions.assertEquals(Pass(Black), Search(uniform, 50).move(twoEyes).success.value)

  @Test def testAnEyeOfTheOpponentIsNoOwnEye(): Unit =
    // White to move: the two points are Black's eyes, not White's
    val white = Game(3, twoEyes.goban, Array[Move | Pass](Move(2, 2, 2, Black)), Map(), 0.5)
    Assertions.assertFalse(Search.offersPass(white, List(Position(1, 1, 1))))
    Assertions.assertTrue(Search.offersPass(white, List()))

  @Test def testOffersThePassInReplyToAPass(): Unit =
    val game = played(3, 0.5, Move(1, 1, 1, Black), Pass(White))
    Assertions.assertTrue(Search.offersPass(game, game.possibleMoves(Black)))

  @Test def testFollowsThePriorsWhenTheValuesAreEqual(): Unit =
    val preferred = FakeEvaluator(Map(62 -> 5f), 0.0)
    val move = Search(preferred, 20).move(Game.start(5).success.value).success.value
    Assertions.assertEquals(Move(Position(3, 3, 3), Black), move)

  @Test def testNetworkValuesAreForThePlayerToMove(): Unit =
    // the player to move loses when the opponent has the centre, so Black takes it
    val centre = Position(3, 3, 3)
    val evaluator: Evaluator = game =>
      val value = if game.at(centre) == !game.moveColor then -1.0 else 0.0
      Success(Evaluation(IndexedSeq.fill(Encoding.actionCount(game.size))(0f), value))
    val move = Search(evaluator, 300).move(Game.start(5).success.value).success.value
    Assertions.assertEquals(Move(centre, Black), move)

  @Test def testGameThatIsOverHasNoMove(): Unit =
    val over = played(3, 0.5, Pass(Black), Pass(White))
    val error = Search(uniform, 10).move(over).failure.exception
    Assertions.assertInstanceOf(classOf[MoveEngineError], error)

  /** The visits of `action` at the root of the search of `choice`, 0 if it has none. */
  private def visitsOf(choice: SelfPlayMove, action: Int): Int =
    choice.visits.find(_.action == action).fold(0)(_.visits)

  private def mostVisits(choice: SelfPlayMove): Int = choice.visits.map(_.visits).max

  @Test def testSelfPlayVisitsAreTheRootVisitsOfLegalActionsByAscendingAction(): Unit =
    val game = played(3, 0.5, Move(1, 1, 1, Black), Move(2, 2, 2, White))
    val choice =
      Search(uniform, 30).selfPlayMove(game, Random(1), sample = true, noise = true).success.value
    // every simulation follows one edge of the root
    Assertions.assertEquals(30, choice.visits.map(_.visits).sum)
    Assertions.assertTrue(choice.visits.forall(_.visits > 0), choice.visits.toString)
    val actions = choice.visits.map(_.action)
    Assertions.assertEquals(actions.sorted.distinct, actions)
    Assertions.assertTrue(actions.forall(legalActions(game)), actions.toString)
    Assertions.assertTrue(visitsOf(choice, Encoding.action(choice.move, 3)) > 0)

  @Test def testSelfPlayMoveWithoutSamplingIsTheMostVisited(): Unit =
    val start = Game.start(5).success.value
    (1 to 5).foreach { seed =>
      val choice =
        Search(uniform, 40).selfPlayMove(start, Random(seed), sample = false, noise = true)
          .success.value
      Assertions.assertEquals(mostVisits(choice), visitsOf(choice, Encoding.action(choice.move, 5)))
    }

  @Test def testSelfPlayMoveIsReproducible(): Unit =
    val start = Game.start(5).success.value
    def choice(seed: Long) =
      Search(
        uniform,
        20
      ).selfPlayMove(start, Random(seed), sample = true, noise = true).success.value
    Assertions.assertEquals(choice(4), choice(4))

  @Test def testNoiseMakesSelfPlayExplore(): Unit =
    // uniform priors and values: without noise and sampling every seed would play the same
    val start = Game.start(5).success.value
    val moves = (1 to 10).map { seed =>
      Search(
        uniform,
        20
      ).selfPlayMove(start, Random(seed), sample = false, noise = true).success.value.move
    }
    Assertions.assertTrue(moves.distinct.length > 1, moves.toString)

  @Test def testWithoutNoiseTheMostVisitedMoveDoesNotDependOnTheSeed(): Unit =
    val start = Game.start(5).success.value
    val moves = (1 to 10).map { seed =>
      Search(uniform, 20).selfPlayMove(start, Random(seed), sample = false, noise = false)
        .success.value.move
    }
    Assertions.assertEquals(List(Search(uniform, 20).move(start).success.value), moves.distinct)

  @Test def testWithoutNoiseASampledMoveStillDependsOnTheSeed(): Unit =
    val start = Game.start(5).success.value
    val moves = (1 to 10).map { seed =>
      Search(uniform, 20).selfPlayMove(start, Random(seed), sample = true, noise = false)
        .success.value.move
    }
    Assertions.assertTrue(moves.distinct.length > 1, moves.toString)

  @Test def testSelfPlayStillTakesTheWinningPass(): Unit =
    val choice = Search(
      uniform,
      50
    ).selfPlayMove(afterWhitePassed(0.5), Random(1), sample = false, noise = true)
    Assertions.assertEquals(Pass(Black), choice.success.value.move)

  @Test def testGameThatIsOverHasNoSelfPlayMove(): Unit =
    val over = played(3, 0.5, Pass(Black), Pass(White))
    val error = Search(
      uniform,
      10
    ).selfPlayMove(over, Random(1), sample = true, noise = true).failure.exception
    Assertions.assertInstanceOf(classOf[MoveEngineError], error)

  @Test def testSampledSelfPlayMovesFollowTheVisits(): Unit =
    // two favoured actions: the most visited move is one of them, a sampled one need not be
    val favoured = FakeEvaluator(Map(0 -> 3f, 62 -> 3f), 0.0)
    val start = Game.start(5).success.value
    val choices = (1 to 200).map { seed =>
      Search(
        favoured,
        10
      ).selfPlayMove(start, Random(seed), sample = true, noise = true).success.value
    }
    val visits = choices.map(choice => visitsOf(choice, Encoding.action(choice.move, 5)))
    Assertions.assertTrue(choices.map(_.move).distinct.length > 1)
    Assertions.assertTrue(visits.forall(_ > 0), visits.toString)
    Assertions.assertTrue(
      choices.zip(visits).exists((choice, played) => played < mostVisits(choice)),
      "every sampled move was the most visited one"
    )
