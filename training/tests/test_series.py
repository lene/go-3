from typing import Any

from go3d_training import series

BOTS = ("a", "b")


def line(player: int, bot: str, wins: int, games: int = 10) -> dict[str, Any]:
    return {"player": player, "opponent": {"strategy": bot}, "wins": wins, "games": games}


def test_a_generation_has_played_a_bot_once_the_test_log_names_both() -> None:
    tests = [line(1, "a", 5), line(2, "b", 5), {"player": 1, "opponent": {"generation": 0}}]
    assert series.missing(tests, 1, BOTS) == ["b"]
    assert series.missing(tests, 2, BOTS) == ["a"]
    assert series.missing(tests, 3, BOTS) == ["a", "b"]


def test_the_win_rate_is_of_the_games_of_the_lines_and_ignores_bad_counts() -> None:
    assert series.win_rate([line(1, "a", 3), line(1, "b", 9)]) == 0.6
    assert series.win_rate([line(1, "a", 11)]) is None
    assert series.win_rate([]) is None


def test_the_bot_win_rate_of_a_generation_leaves_out_generation_opponents() -> None:
    tests = [
        line(1, "a", 2),
        line(1, "b", 4),
        {"player": 1, "opponent": {"generation": 0}, "wins": 10, "games": 10},
        line(2, "a", 10),
    ]
    assert series.bot_win_rate(tests, 1) == 0.3
    assert series.bot_win_rate(tests, 3) is None


def test_the_series_is_offered_for_the_newest_generation_that_has_not_played_it() -> None:
    tests = [line(1, "a", 5), line(1, "b", 5)]
    assert series.offer(tests, [0, 1], BOTS) is None
    assert series.offer(tests, [0, 1, 2], BOTS) == 2
    assert series.offer(tests + [line(2, "a", 1)], [0, 1, 2], BOTS) == 2
    assert series.offer([], [0], BOTS) is None
    assert series.offer([], [], BOTS) is None


def test_a_size_whose_models_trounce_the_bots_is_saturated_and_offered_no_series() -> None:
    won = [line(1, "a", 9), line(1, "b", 10)]
    assert series.saturated(won, [0, 1, 2], BOTS)
    assert series.offer(won, [0, 1, 2], BOTS) is None
    close = [line(1, "a", 9), line(1, "b", 8)]
    assert not series.saturated(close, [0, 1, 2], BOTS)
    assert series.offer(close, [0, 1, 2], BOTS) == 2


def test_only_the_newest_generation_with_a_whole_series_decides_saturation() -> None:
    tests = [line(1, "a", 10), line(1, "b", 10), line(2, "a", 3), line(2, "b", 3)]
    assert not series.saturated(tests, [0, 1, 2], BOTS)
    # a series that is not whole yet is passed over for the one before
    partial = tests + [line(3, "a", 0)]
    assert not series.saturated(partial, [0, 1, 2, 3], BOTS)
    assert not series.saturated([], [0, 1], BOTS)


def test_the_view_gives_the_settings_and_the_offer() -> None:
    view = series.view([], [0, 1])
    assert view["bots"] == list(series.BOTS)
    assert (view["games"], view["simulations"]) == (series.GAMES, series.SIMULATIONS)
    assert (view["saturated"], view["offer"]) == (False, 1)
