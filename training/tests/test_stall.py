import json
from pathlib import Path

import pytest

from go3d_training.common import CONVOLUTIONAL
from go3d_training.stall import (
    Rejection,
    cycle_match,
    diagnosis,
    distinct_openings,
    in_use,
    rejections_of,
    stalled,
)
from go3d_training.store import match_log_path, record_dir, rejected_dir
from go3d_training.store import test_log_path as log_of_tests

SIZE = 5
# the wins of 100 of every candidate that lost its match at least twice, up to 2026-12-24, per
# size and generation; all but generation 10 of size 9 were promoted at the next attempt
HISTORY = {
    (5, 19): [45, 48],
    (5, 21): [45, 47],
    (5, 22): [45, 54],
    (5, 25): [44, 49],
    (5, 27): [48, 51],
    (5, 28): [51, 43],
    (5, 29): [46, 51],
    (5, 30): [48, 44, 44, 49, 46, 53],
    (5, 17): [50, 54],
    (7, 9): [55, 52],
    (7, 15): [45, 50],
    (7, 24): [46, 53, 49],
    (7, 25): [34, 51, 54, 51],
    (9, 3): [51, 51, 47, 41],
    (9, 4): [52, 32, 43, 48],
    (9, 5): [34, 55],
    (9, 10): [46, 42, 53, 49, 53, 35, 54, 51],
}


def rejections(wins: list[int]) -> list[Rejection]:
    return [Rejection(number, won, 100, 55, {}) for number, won in enumerate(wins, start=1)]


def test_the_rule_replayed_over_the_matches_played():
    found = {
        key: [n for n in range(1, len(wins) + 1) if stalled(rejections(wins[:n]))]
        for key, wins in HISTORY.items()
    }
    at_three = {key for key, attempts in found.items() if 3 in attempts}
    assert {key for key, attempts in found.items() if attempts} == at_three
    assert at_three == {(5, 30), (7, 24), (7, 25), (9, 3), (9, 4), (9, 10)}


def test_matches_of_different_lengths_are_pooled():
    longer = [Rejection(1, 50, 100, 55, {}), Rejection(2, 104, 200, 110, {})]
    assert not stalled([*longer, Rejection(3, 109, 200, 110, {})])
    assert stalled([*longer, Rejection(3, 100, 200, 110, {})])


def training(policy: float = 5.0, value: float = 0.5, **changes) -> dict:
    losses = [{"epoch": 1, "validation_policy": policy, "validation_value": value}]
    known = {"uniform_policy": 5.7, "value_baseline": 1.0, "best_epoch": 1, "losses": losses}
    return {"learning_rate": 1e-3, "policy_head": "flat", **known, **changes}


def reject(
    models: Path, generation: int, attempt: int, wins: int, metrics: dict, **changes
) -> None:
    directory = rejected_dir(models, SIZE, generation, attempt)
    directory.mkdir(parents=True)
    (directory / "training.json").write_text(json.dumps(metrics, indent=2))
    line = {"generation": generation, "attempt": attempt, "candidate_wins": wins}
    with match_log_path(models, SIZE).open("a") as log:
        log.write(json.dumps({**line, "games": 100, "threshold": 55, **changes}) + "\n")


def play_cycle(models: Path, generation: int, wins: int, **changes) -> None:
    line = {"player": generation, "attempt": 1, "opponent": {"generation": generation - 2}}
    with log_of_tests(models, SIZE).open("a") as log:
        log.write(json.dumps({**line, "wins": wins, "games": 100, **changes}) + "\n")


def add_games(records: Path, generation: int, openings: list[int]) -> None:
    directory = record_dir(records, SIZE, generation)
    directory.mkdir(parents=True)
    for number, x in enumerate(openings):
        moves = [{"position": {"x": x, "y": 1, "z": 1}, "color": {"color": "@"}}, {"color": "O"}]
        (directory / f"{number:06d}.json").write_text(json.dumps({"game": {"moves": moves}}))


def test_only_rejections_of_the_recipe_in_use_count(tmp_path):
    for attempt, rate in enumerate((1e-2, 1e-3, 1e-3, 1e-2, 1e-3), start=1):
        reject(tmp_path, 3, attempt, 45, training(learning_rate=rate))
    rejected_dir(tmp_path, SIZE, 3, 6).mkdir()  # neither metrics nor a line in the match log
    assert [each.attempt for each in rejections_of(tmp_path, SIZE, 3)] == [2, 3, 5]
    assert rejections_of(tmp_path, SIZE, 4) == []


def test_the_threshold_of_a_match_that_stopped_early_is_that_for_the_games_played(tmp_path):
    stopped = {"games": 180, "planned_games": 200, "threshold": 110}
    for attempt in (1, 2, 3):
        # 80 of 180, or 98 of 198: the 100th loss ended the match
        reject(tmp_path, 3, attempt, 80, training(), **stopped)
        reject(tmp_path, 4, attempt, 98, training(), **{**stopped, "games": 198})
    assert [each.threshold for each in rejections_of(tmp_path, SIZE, 3)] == [99.0] * 3
    assert stalled(rejections_of(tmp_path, SIZE, 3))
    assert stalled(rejections_of(tmp_path, SIZE, 4))
    # against 110 of 180 games this would be a stall, with 110 of 200 it is not
    close = [Rejection(n, 94, 180, 110 * 180 / 200, {}) for n in (1, 2, 3)]
    assert not stalled(close)


def test_the_first_recipe_of_size_9_is_not_in_use_any_more():
    assert not in_use(9, {"learning_rate": 1e-3})
    assert not in_use(9, {"learning_rate": 1e-4})  # the flat head, not named before 0.8.4
    before = {"learning_rate": 1e-4, "policy_head": CONVOLUTIONAL}
    assert not in_use(9, before)  # the results counted in full before 0.8.9
    assert in_use(9, {**before, "value_weight": 0.1})
    assert in_use(5, {"learning_rate": 1e-3})


def test_the_best_candidate_of_a_stall_plays_its_grandparent_once(tmp_path):
    for attempt, wins in enumerate((44, 51), start=1):
        reject(tmp_path, 3, attempt, wins, training())
    assert cycle_match(tmp_path, SIZE, 3) is None  # not stalled yet
    reject(tmp_path, 3, 3, 47, training())
    assert cycle_match(tmp_path, SIZE, 3) == 2
    play_cycle(tmp_path, 3, 60, attempt=None)  # by the generation, not by a candidate for it
    assert cycle_match(tmp_path, SIZE, 3) == 2
    play_cycle(tmp_path, 3, 60)
    assert cycle_match(tmp_path, SIZE, 3) is None


def test_a_candidate_for_generation_1_has_no_grandparent(tmp_path):
    for attempt in (1, 2, 3):
        reject(tmp_path, 1, attempt, 45, training())
    assert stalled(rejections_of(tmp_path, SIZE, 1))
    assert cycle_match(tmp_path, SIZE, 1) is None


def test_the_openings_are_those_of_the_newest_games(tmp_path):
    assert distinct_openings(tmp_path, SIZE, 0) is None
    add_games(tmp_path, 0, [9] * 50 + list(range(100)))
    assert distinct_openings(tmp_path, SIZE, 0) == 1.0


@pytest.mark.parametrize(
    ("metrics", "openings", "cycle", "cause"),
    [
        (training(policy=5.69), [1, 2], 60, "the policy learns next to nothing (gain 0.010)"),
        (training(value=0.98), [1, 2], 60, "the value does not hold for games it has not seen"),
        (training(), [1, 1, 1, 2, 1], 60, "self-play repeats itself (40% of the openings"),
        (training(), [1, 2], 40, "is forgotten (won 40 of 100 games against generation 1)"),
        (training(), [1, 2], 45, "none of the known causes"),
        ({"learning_rate": 1e-3}, [1, 2], 60, "none of the known causes"),
    ],
)
def test_the_diagnosis_names_the_cause_that_the_numbers_show(
    tmp_path, metrics, openings, cycle, cause
):
    for attempt in (1, 2, 3):
        reject(tmp_path, 3, attempt, 47, metrics)
    add_games(tmp_path / "records", 2, openings)
    play_cycle(tmp_path, 3, cycle)
    text = diagnosis(tmp_path, tmp_path / "records", SIZE, 3)
    assert text.startswith("candidate 3 won 141 of 300 games in 3 matches with this recipe")
    assert cause in text
    assert ";" not in text  # no other cause
    assert "\n" not in text
