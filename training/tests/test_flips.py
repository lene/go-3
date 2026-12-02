import json
from pathlib import Path

import pytest

from go3d_training.encoding import Color
from go3d_training.flips import FlipRate, directory_records, flip_rate, flips, main, report
from go3d_training.records import RecordError, load_record

SIZE = 5


def write_changed(source: Path, directory: Path, change=lambda record: None) -> Path:
    """A copy of the record at `source` in `directory`, changed by `change`."""
    record = json.loads(source.read_text())
    change(record)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / source.name
    target.write_text(json.dumps(record))
    return target


def _won_by_the_captures(record):
    # the fixture's Black captured one White stone: one point less of area loses at komi 4.5,
    # and the captured stone makes it a win again
    record["score"] = {"black": record["score"]["white"] + 4, "white": record["score"]["white"]}
    record["winner"] = "white"


def exited(args: list[str], capsys) -> tuple[int | str | None, str]:
    with pytest.raises(SystemExit) as exit_info:
        main(args)
    return exit_info.value.code, capsys.readouterr().err


def test_captures_are_counted_for_the_side_that_made_them(fixture_record_path):
    record = load_record(fixture_record_path, SIZE, 0)
    assert record.captured_by(Color.BLACK) == 1
    assert record.captured_by(Color.WHITE) == 0


def test_fixture_does_not_flip(fixture_record_path):
    assert not flips(load_record(fixture_record_path, SIZE, 0))


def test_game_won_by_the_captures_flips(fixture_record_path, tmp_path):
    path = write_changed(fixture_record_path, tmp_path, _won_by_the_captures)
    assert flips(load_record(path, SIZE, 0))


def test_flips_are_pooled_over_the_directories(fixture_record_path, tmp_path):
    write_changed(fixture_record_path, tmp_path / "0")
    write_changed(fixture_record_path, tmp_path / "1", _won_by_the_captures)
    records = directory_records([tmp_path / "0", tmp_path / "1"], SIZE)
    assert flip_rate(records) == FlipRate(games=2, flips=1)


def test_records_of_any_generation_are_counted(fixture_record_path, tmp_path):
    write_changed(fixture_record_path, tmp_path, lambda record: record.update(generation=4))
    assert [record.generation for record in directory_records([tmp_path], SIZE)] == [4]


@pytest.mark.parametrize(
    "games, flipped, fires", [(10, 1, True), (11, 1, False), (10, 0, False), (0, 0, False)]
)
def test_stop_rule_fires_from_ten_percent_unrounded(games, flipped, fires):
    assert FlipRate(games, flipped).stop_rule_fires is fires


def test_report_names_the_rate_and_the_stop_rule():
    assert report(FlipRate(200, 7), 9) == (
        "size 9: 7 of 200 games flip, 3.5%: below 10%, the stop rule does not fire"
    )
    assert report(FlipRate(20, 2), 7) == (
        "size 7: 2 of 20 games flip, 10.0%: at least 10%, the stop rule fires"
    )


def test_main_reports_the_flip_rate(fixture_record_path, tmp_path, capsys):
    write_changed(fixture_record_path, tmp_path, _won_by_the_captures)
    main(["--size", str(SIZE), str(tmp_path)])
    assert capsys.readouterr().out == f"{report(FlipRate(1, 1), SIZE)}\n"


def test_main_reads_size_9_records(tmp_path, capsys, short_record):
    short_record(tmp_path, 9, 3)
    main(["--size", "9", str(tmp_path)])
    assert capsys.readouterr().out == f"{report(FlipRate(1, 0), 9)}\n"


@pytest.mark.parametrize(
    "args, change",
    [
        (["--size", "9"], lambda record: None),
        (["--size", str(SIZE)], lambda record: record.update(contract_version=2)),
    ],
)
def test_record_of_another_size_or_version_is_refused_by_name(
    fixture_record_path, tmp_path, capsys, args, change
):
    path = write_changed(fixture_record_path, tmp_path, change)
    code, error = exited([*args, str(tmp_path)], capsys)
    assert code == 2
    assert str(path) in error


def test_directory_without_records_is_an_error(tmp_path, capsys):
    code, error = exited(["--size", str(SIZE), str(tmp_path)], capsys)
    assert code == 2
    assert str(tmp_path) in error


def test_missing_directory_is_an_error(tmp_path):
    with pytest.raises(RecordError, match=str(tmp_path / "none")):
        list(directory_records([tmp_path / "none"], SIZE))


def test_other_sizes_are_refused_naming_the_sizes(tmp_path, capsys):
    code, error = exited(["--size", "11", str(tmp_path)], capsys)
    assert code == 2
    assert "5, 7, 9" in error
