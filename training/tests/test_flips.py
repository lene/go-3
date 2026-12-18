import json
from pathlib import Path

import pytest

from go3d_training.encoding import Color
from go3d_training.flips import (
    PROBE_KOMI,
    FlipRate,
    FlipRates,
    directory_records,
    flip_rate,
    flips,
    main,
    report,
)
from go3d_training.records import RecordError, load_record

SIZE = 5
GAME_KOMI = 4.5  # the komi of the fixture record


def write_changed(source: Path, directory: Path, change=lambda record: None) -> Path:
    """A copy of the record at `source` in `directory`, changed by `change`."""
    record = json.loads(source.read_text())
    change(record)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / source.name
    target.write_text(json.dumps(record))
    return target


def _with_margin(record, margin: int) -> None:
    """Black's area `margin` points above White's, and the winner that gives at the record's
    komi."""
    white = record["score"]["white"]
    record["score"] = {"black": white + margin, "white": white}
    record["winner"] = "black" if margin > record["komi"] else "white"


def _won_by_the_captures(record):
    # the fixture's Black captured two White stones: 4 points of area lose at komi 4.5, and the
    # captured stones make it a win; at komi 0.5 Black wins either way
    _with_margin(record, 4)


def _tied_area(record):
    # a tied area loses for Black at komi 0.5, and its captured stones make it a win; at komi
    # 4.5 White wins either way
    _with_margin(record, 0)


def _white_captures_three(record):
    """White's last stone move captures the last three Black stones placed before it."""
    moves = record["game"]["moves"]
    index = max(i for i, move in enumerate(moves) if i % 2 == 1 and not move.get("pass"))
    black = [move for i, move in enumerate(moves[:index]) if i % 2 == 0 and not move.get("pass")]
    record["game"]["captures"][str(index)] = black[-3:]


def _overturned_by_white(record):
    # Black wins the area by 5 at komi 4.5; with two captures for Black and three for White,
    # 7 against 3 + 4.5 loses
    _white_captures_three(record)
    _with_margin(record, 5)


def _not_overturned_by_white(record):
    # Black wins the area by 8: with the captures, 10 against 3 + 4.5 still wins
    _white_captures_three(record)
    _with_margin(record, 8)


def exited(args: list[str], capsys) -> tuple[int | str | None, str]:
    with pytest.raises(SystemExit) as exit_info:
        main(args)
    return exit_info.value.code, capsys.readouterr().err


def test_captures_are_counted_for_the_side_that_made_them(fixture_record_path, tmp_path):
    record = load_record(fixture_record_path, SIZE, 0)
    assert record.captured_by(Color.BLACK) == 2
    assert record.captured_by(Color.WHITE) == 0
    changed = load_record(
        write_changed(fixture_record_path, tmp_path, _white_captures_three), SIZE, 0
    )
    assert changed.captured_by(Color.BLACK) == 2
    assert changed.captured_by(Color.WHITE) == 3


def test_fixture_flips_at_its_komi_only(fixture_record_path):
    # Black's area is 3 points above White's: a loss at komi 4.5 that its 2 captures make a win,
    # a win at komi 0.5 either way
    record = load_record(fixture_record_path, SIZE, 0)
    assert record.margin == 3
    assert not flips(record, PROBE_KOMI)
    assert flips(record, GAME_KOMI)


@pytest.mark.parametrize(
    "change, at_probe_komi, at_game_komi",
    [
        (_won_by_the_captures, False, True),
        (_tied_area, True, False),
        (_overturned_by_white, False, True),
        (_not_overturned_by_white, False, False),
    ],
)
def test_flips_at_the_komi(fixture_record_path, tmp_path, change, at_probe_komi, at_game_komi):
    record = load_record(write_changed(fixture_record_path, tmp_path, change), SIZE, 0)
    assert record.komi == GAME_KOMI
    assert flips(record, PROBE_KOMI) is at_probe_komi
    assert flips(record, GAME_KOMI) is at_game_komi


def test_flips_are_pooled_over_the_directories(fixture_record_path, tmp_path):
    write_changed(fixture_record_path, tmp_path / "0", _tied_area)
    write_changed(fixture_record_path, tmp_path / "1", _won_by_the_captures)
    write_changed(fixture_record_path, tmp_path / "2", _not_overturned_by_white)
    directories = [tmp_path / name for name in ("0", "1", "2")]
    assert flip_rate(directory_records(directories, SIZE)) == FlipRates(
        at_probe_komi=FlipRate(games=3, flips=1), at_game_komi=FlipRate(games=3, flips=1)
    )


def test_records_of_both_versions_are_counted(
    fixture_record_path, fixture_v1_record_path, tmp_path
):
    write_changed(fixture_record_path, tmp_path / "2", _won_by_the_captures)
    write_changed(fixture_v1_record_path, tmp_path / "1", _won_by_the_captures)
    directories = [tmp_path / "1", tmp_path / "2"]
    assert flip_rate(directory_records(directories, SIZE)) == FlipRates(
        at_probe_komi=FlipRate(games=2, flips=0), at_game_komi=FlipRate(games=2, flips=2)
    )


def test_records_of_any_generation_are_counted(fixture_record_path, tmp_path):
    write_changed(fixture_record_path, tmp_path, lambda record: record.update(generation=4))
    assert [record.generation for record in directory_records([tmp_path], SIZE)] == [4]


@pytest.mark.parametrize(
    "games, flipped, fires", [(10, 1, True), (11, 1, False), (10, 0, False), (0, 0, False)]
)
def test_stop_rule_fires_from_ten_percent_unrounded(games, flipped, fires):
    assert FlipRate(games, flipped).stop_rule_fires is fires


def test_report_judges_the_stop_rule_at_the_probe_komi_only():
    assert report(FlipRates(FlipRate(200, 7), FlipRate(200, 30)), 9) == (
        "size 9 at komi 0.5: 7 of 200 games flip, 3.5%: below 10%, the stop rule does not fire\n"
        "size 9 at each game's komi: 30 of 200 games flip, 15.0%, for information"
    )
    assert report(FlipRates(FlipRate(20, 2), FlipRate(20, 0)), 7) == (
        "size 7 at komi 0.5: 2 of 20 games flip, 10.0%: at least 10%, the stop rule fires\n"
        "size 7 at each game's komi: 0 of 20 games flip, 0.0%, for information"
    )


def test_main_reports_the_flip_rates(fixture_record_path, tmp_path, capsys):
    write_changed(fixture_record_path, tmp_path, _won_by_the_captures)
    main(["--size", str(SIZE), str(tmp_path)])
    rates = FlipRates(at_probe_komi=FlipRate(1, 0), at_game_komi=FlipRate(1, 1))
    assert capsys.readouterr().out == f"{report(rates, SIZE)}\n"


def test_main_reads_size_9_records(tmp_path, capsys, short_record):
    short_record(tmp_path, 9, 3)
    main(["--size", "9", str(tmp_path)])
    assert capsys.readouterr().out == f"{report(FlipRates(FlipRate(1, 0), FlipRate(1, 0)), 9)}\n"


@pytest.mark.parametrize(
    "args, change",
    [
        (["--size", "9"], lambda record: None),
        (["--size", str(SIZE)], lambda record: record.update(contract_version=3)),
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


def test_empty_directory_among_others_is_an_error(fixture_record_path, tmp_path, capsys):
    write_changed(fixture_record_path, tmp_path / "0")
    (tmp_path / "1").mkdir()
    code, error = exited(["--size", str(SIZE), str(tmp_path / "0"), str(tmp_path / "1")], capsys)
    assert code == 2
    assert f"no records in {tmp_path / '1'}" in error


def test_missing_directory_is_an_error(tmp_path):
    with pytest.raises(RecordError, match=str(tmp_path / "none")):
        list(directory_records([tmp_path / "none"], SIZE))


def test_other_sizes_are_refused_naming_the_sizes(tmp_path, capsys):
    code, error = exited(["--size", "15", str(tmp_path)], capsys)
    assert code == 2
    assert "5, 7, 9, 11, 13" in error
