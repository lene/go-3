"""The komi of a promotion match, fitted to the margins of the last one."""

import json

from go3d_training.match_komi import match_komi
from go3d_training.state import PROGRESS_FILE
from go3d_training.store import candidate_dir, match_log_path

SIZE = 9


def log(models, *lines):
    path = match_log_path(models, SIZE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        file.writelines(json.dumps(line) + "\n" for line in lines)


def progress(models, generation, text):
    directory = candidate_dir(models, SIZE, generation)
    directory.mkdir(parents=True)
    (directory / PROGRESS_FILE).write_text(text)


def test_newest_match_with_margins_gives_the_komi(tmp_path):
    log(tmp_path, {"margins": [9, 11]}, {"margins": [-16, -14, -12, 8]}, {"games": 100})
    assert match_komi(tmp_path, SIZE, 15, first=None) == -12.5


def test_match_whose_margins_are_all_missing_is_passed_over(tmp_path):
    log(tmp_path, {"margins": [-6, -4]}, {"margins": []})
    assert match_komi(tmp_path, SIZE, 15, first=None) == -4.5


def test_first_komi_counts_only_until_a_match_has_margins(tmp_path):
    log(tmp_path, {"games": 100})
    assert match_komi(tmp_path, SIZE, 15, first=-13.5) == -13.5
    log(tmp_path, {"margins": [-6, -4]})
    assert match_komi(tmp_path, SIZE, 15, first=-13.5) == -4.5


def test_without_margins_the_engine_takes_the_candidates_komi(tmp_path):
    assert match_komi(tmp_path, SIZE, 15, first=None) is None


def test_an_interrupted_match_goes_on_at_its_own_komi(tmp_path):
    log(tmp_path, {"margins": [-6, -4]})
    progress(tmp_path, 15, '{"game": 0, "komi": -13.5}\n{"game": 1, "ko')
    assert match_komi(tmp_path, SIZE, 15, first=2.5) == -13.5
    assert match_komi(tmp_path, SIZE, 16, first=2.5) == -4.5


def test_a_match_interrupted_before_0_8_8_goes_on_at_the_candidates_komi(tmp_path):
    progress(tmp_path, 15, '{"game": 0}\n')
    assert match_komi(tmp_path, SIZE, 15, first=-13.5) is None


def test_a_progress_file_without_a_finished_game_does_not_set_the_komi(tmp_path):
    progress(tmp_path, 15, '{"ga')
    assert match_komi(tmp_path, SIZE, 15, first=-13.5) == -13.5
