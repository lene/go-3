"""The komi of a promotion match, fitted to the margins of the last one."""

import json

import pytest

from go3d_training.match_komi import LEAST_MARGINS, fair_komi, match_komi
from go3d_training.state import PROGRESS_FILE
from go3d_training.store import candidate_dir, match_log_path

SIZE = 9


def margins(as_black, as_white, count=LEAST_MARGINS):
    return {"margins_as_black": [as_black] * count, "margins_as_white": [as_white] * count}


def log(models, *lines):
    path = match_log_path(models, SIZE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        file.writelines(json.dumps(line) + "\n" for line in lines)


def progress(models, generation, text):
    directory = candidate_dir(models, SIZE, generation)
    directory.mkdir(parents=True)
    (directory / PROGRESS_FILE).write_text(text)


@pytest.mark.parametrize(
    ("as_black", "as_white", "komi"),
    [
        ([10, 8, 30], [-22, -20, -90], -5.5),  # medians 10 and -22
        ([-10], [-21], -15.5),
        ([3], [4], 3.5),
        ([729], [729], 728.5),  # the largest valid komi
        ([-729], [-729], -728.5),
    ],
)
def test_the_fair_komi_is_midway_between_the_medians_of_the_colours(as_black, as_white, komi):
    assert fair_komi(as_black, as_white, SIZE) == komi


def test_one_more_game_of_a_colour_does_not_move_the_komi():
    # a candidate that wins every game, in a match that stopped early
    assert fair_komi([45] * 31, [-75] * 30, SIZE) == -14.5
    assert fair_komi([45] * 30, [-75] * 31, SIZE) == -14.5


def test_newest_match_with_margins_gives_the_komi(tmp_path):
    log(tmp_path, margins(20, 10), margins(-9, -18), {"games": 100})
    assert match_komi(tmp_path, SIZE, 15, first=None) == -13.5


def test_a_match_with_few_margins_of_a_colour_is_passed_over(tmp_path):
    # as of a match that 0.8.7 began and 0.8.8 finished
    few = {**margins(21, 21), "margins_as_white": [21] * (LEAST_MARGINS - 1)}
    log(tmp_path, few)
    assert match_komi(tmp_path, SIZE, 15, first=-13.5) == -13.5
    log(tmp_path, margins(-4, -5), few)
    assert match_komi(tmp_path, SIZE, 15, first=-13.5) == -4.5


def test_first_komi_counts_only_until_a_match_has_margins(tmp_path):
    log(tmp_path, {"games": 100})
    assert match_komi(tmp_path, SIZE, 15, first=-13.5) == -13.5
    log(tmp_path, margins(-4, -5))
    assert match_komi(tmp_path, SIZE, 15, first=-13.5) == -4.5


def test_without_margins_the_engine_takes_the_candidates_komi(tmp_path):
    assert match_komi(tmp_path, SIZE, 15, first=None) is None


def test_an_interrupted_match_goes_on_at_its_own_komi(tmp_path):
    log(tmp_path, margins(-4, -5))
    progress(tmp_path, 15, '{"game": 0, "komi": -13.5}\n{"game": 1, "ko')
    assert match_komi(tmp_path, SIZE, 15, first=2.5) == -13.5
    assert match_komi(tmp_path, SIZE, 16, first=2.5) == -4.5


def test_a_match_interrupted_before_0_8_8_goes_on_at_the_candidates_komi(tmp_path):
    progress(tmp_path, 15, '{"game": 0}\n')
    assert match_komi(tmp_path, SIZE, 15, first=-13.5) is None


def test_a_progress_file_without_a_finished_game_does_not_set_the_komi(tmp_path):
    progress(tmp_path, 15, '{"ga')
    assert match_komi(tmp_path, SIZE, 15, first=-13.5) == -13.5
