import math

import pytest

from go3d_training.ratings import ELO_SCALE, VIRTUAL_WINS, Result, fit


def elo(wins: float, losses: float) -> float:
    """The rating difference of two players that met only each other, with the virtual draw."""
    return ELO_SCALE * math.log10((wins + VIRTUAL_WINS) / (losses + VIRTUAL_WINS))


def test_two_players_differ_by_the_ratio_of_their_wins() -> None:
    ratings = fit([Result("one", "zero", 60, 100)], anchor="zero")
    assert ratings["zero"] == 0
    assert ratings["one"] == pytest.approx(elo(60, 40), abs=1e-6)


def test_the_anchor_without_games_is_rated_0() -> None:
    assert fit([], anchor="zero") == {"zero": 0}


def test_a_player_that_won_every_game_has_a_finite_rating() -> None:
    ratings = fit([Result("one", "zero", 10, 10)], anchor="zero")
    assert ratings["one"] == pytest.approx(elo(10, 0), abs=1e-6)
    assert math.isfinite(ratings["one"])


def test_a_player_not_connected_to_the_anchor_has_no_rating() -> None:
    ratings = fit([Result("one", "zero", 6, 10), Result("a", "b", 5, 10)], anchor="zero")
    assert set(ratings) == {"zero", "one"}


def test_a_chain_adds_up() -> None:
    results = [Result("one", "zero", 75, 100), Result("two", "one", 75, 100)]
    ratings = fit(results, anchor="zero")
    assert ratings["one"] == pytest.approx(elo(75, 25), abs=1e-6)
    assert ratings["two"] == pytest.approx(2 * elo(75, 25), abs=1e-6)


def test_results_of_a_pair_add_up_in_any_order() -> None:
    results = [
        Result("one", "zero", 6, 10),
        Result("zero", "one", 3, 10),
        Result("bot", "one", 2, 10),
    ]
    apart = fit(results, anchor="zero")
    together = fit([Result("one", "zero", 13, 20), Result("bot", "one", 2, 10)], anchor="zero")
    assert fit(list(reversed(results)), anchor="zero") == pytest.approx(apart)
    assert apart == pytest.approx(together)


def test_the_fit_is_the_maximum_likelihood_of_the_games() -> None:
    # a triangle, which no pair alone decides: the fit's gradient vanishes at the ratings
    results = [
        Result("one", "zero", 70, 100),
        Result("two", "one", 40, 100),
        Result("two", "zero", 65, 100),
    ]
    ratings = fit(results, anchor="zero")
    with_draws = [
        Result(r.player, r.opponent, r.wins + VIRTUAL_WINS, r.games + 2 * VIRTUAL_WINS)
        for r in results
    ]
    for player in ("one", "two"):
        gradient = 0.0
        for result in with_draws:
            if player in (result.player, result.opponent):
                other = result.opponent if player == result.player else result.player
                wins = result.wins if player == result.player else result.games - result.wins
                expected = result.games / (
                    1 + 10 ** ((ratings[other] - ratings[player]) / ELO_SCALE)
                )
                gradient += wins - expected
        assert gradient == pytest.approx(0, abs=1e-6)


def test_games_against_itself_or_none_do_not_count() -> None:
    assert fit([Result("zero", "zero", 5, 10), Result("one", "zero", 0, 0)], anchor="zero") == {
        "zero": 0
    }
