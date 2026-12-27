import json
import statistics
from pathlib import Path

import numpy as np
import pytest

from go3d_training.encoding import Color, encode
from go3d_training.records import (
    RecordError,
    all_samples,
    load_record,
    load_records,
    refit_komi,
    samples,
)

SIZE = 5


def raw(path: Path) -> dict:
    return json.loads(path.read_text())


def point(move: dict) -> tuple[int, int, int]:
    position = move["position"]
    return position["x"], position["y"], position["z"]


def replayed_planes(record: dict) -> list[np.ndarray]:
    """The planes before each move, replayed straight from the JSON of the record."""
    board: dict[tuple[int, int, int], str] = {}
    planes = []
    moves = record["game"]["moves"]
    for index, move in enumerate(moves):
        black = [p for p, color in board.items() if color == "@"]
        white = [p for p, color in board.items() if color == "O"]
        previous_pass = index > 0 and moves[index - 1].get("pass", False)
        planes.append(encode(SIZE, black, white, index, previous_pass))
        if not move.get("pass", False):
            board[point(move)] = move["color"]["color"]
        for stone in record["game"]["captures"].get(str(index), []):
            del board[point(stone)]
    return planes


def write_changed(source: Path, directory: Path, change) -> Path:
    record = raw(source)
    change(record)
    target = directory / "5" / "0" / source.name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(record))
    return target


def test_fixture_has_captures_and_passes(fixture_record_path):
    game = raw(fixture_record_path)["game"]
    assert game["captures"]
    assert any(move.get("pass", False) for move in game["moves"])


def visit_shares(record: dict) -> np.ndarray:
    """The visits of each move of a version-2 record over its simulations, `[moves, s³ + 1]`."""
    shares = np.zeros((len(record["visits"]), SIZE**3 + 1))
    for move, pairs in enumerate(record["visits"]):
        for action, visits in pairs:
            shares[move, action] = visits / record["simulations"]
    return shares


def test_one_sample_per_move_from_the_replayed_position(fixture_record_path):
    data = raw(fixture_record_path)
    record = load_record(fixture_record_path, SIZE, 0)
    result = samples(record, record.komi)
    moves = len(data["game"]["moves"])
    assert len(result) == moves
    assert result.planes().shape == (moves, 5, SIZE, SIZE, SIZE)
    assert result.policies.shape == (moves, 126)
    assert result.policies.dtype == np.float32
    np.testing.assert_array_equal(result.planes(), np.stack(replayed_planes(data)))
    np.testing.assert_allclose(result.policies, visit_shares(data), atol=1e-7)


def test_version_1_record_gives_its_stored_policies(fixture_v1_record_path):
    data = raw(fixture_v1_record_path)
    assert data["contract_version"] == 1
    result = samples(load_record(fixture_v1_record_path, SIZE, 0), data["komi"])
    np.testing.assert_array_equal(result.planes(), np.stack(replayed_planes(data)))
    np.testing.assert_allclose(result.policies, np.array(data["policies"]), atol=1e-7)


def test_both_versions_of_a_game_give_the_same_samples(fixture_record_path, fixture_v1_record_path):
    visits, policies = raw(fixture_record_path), raw(fixture_v1_record_path)
    assert (visits["contract_version"], policies["contract_version"]) == (2, 1)
    assert visits["game"] == policies["game"]
    # lossless: the visits over the simulations are the stored policies, to the last bit
    np.testing.assert_array_equal(visit_shares(visits), np.array(policies["policies"]))
    v2 = load_record(fixture_record_path, SIZE, 0)
    v1 = load_record(fixture_v1_record_path, SIZE, 0)
    for komi in (v1.komi, v1.margin + 0.5):
        from_visits, from_policies = samples(v2, komi), samples(v1, komi)
        np.testing.assert_array_equal(from_visits.planes(), from_policies.planes())
        np.testing.assert_array_equal(from_visits.policies, from_policies.policies)
        np.testing.assert_array_equal(from_visits.values, from_policies.values)


def test_value_alternates_with_the_player_to_move(fixture_record_path):
    record = load_record(fixture_record_path, SIZE, 0)
    values = samples(record, record.komi).values
    first = 1.0 if record.winner is Color.BLACK else -1.0
    expected = np.array([first * (-1) ** index for index in range(len(values))])
    np.testing.assert_array_equal(values, expected)


def alternating(first: float, count: int) -> np.ndarray:
    return np.array([first * (-1) ** index for index in range(count)], dtype=np.float32)


def test_value_is_the_result_at_the_komi_of_training(fixture_record_path):
    record = load_record(fixture_record_path, SIZE, 0)
    count = len(record.moves)
    # just below the margin Black wins, just above White does, whatever the record's winner
    black_wins = samples(record, record.margin - 0.5).values
    white_wins = samples(record, record.margin + 0.5).values
    np.testing.assert_array_equal(black_wins, alternating(1.0, count))
    np.testing.assert_array_equal(white_wins, alternating(-1.0, count))
    flipped = record.margin + 0.5 if record.winner is Color.BLACK else record.margin - 0.5
    own = samples(record, record.komi).values
    np.testing.assert_array_equal(samples(record, flipped).values, -own)
    assert record.winner_at(record.komi) is record.winner


def test_colours_exchanged_the_label_and_the_side_of_the_komi_change(fixture_record_path):
    record = load_record(fixture_record_path, SIZE, 0)
    count, margin = len(record.moves), record.margin
    assert abs(margin) > 1
    # a lead that beats the komi either way stays a win of the same player, now the other colour
    clear = samples(record, 0.5)
    np.testing.assert_array_equal(clear.exchanged_values, clear.values)
    # a lead that the komi outweighs is a win once the komi counts for that player
    komi = abs(margin) + 0.5 if margin > 0 else -abs(margin) - 0.5
    outweighed = samples(record, komi)
    leader = 1.0 if margin > 0 else -1.0
    np.testing.assert_array_equal(outweighed.values, alternating(-leader, count))
    np.testing.assert_array_equal(outweighed.exchanged_values, alternating(leader, count))
    # the stones are already the player's own and the opponent's: only the label changes
    exchanged = np.arange(count) % 3 == 0
    own, other = clear.planes(), clear.planes(exchanged=exchanged)
    np.testing.assert_array_equal(other[:, [0, 1, 3, 4]], own[:, [0, 1, 3, 4]])
    np.testing.assert_array_equal(other[exchanged, 2], 1 - own[exchanged, 2])
    np.testing.assert_array_equal(other[~exchanged, 2], own[~exchanged, 2])


def test_record_fields(fixture_record_path):
    data = raw(fixture_record_path)
    record = load_record(fixture_record_path, SIZE, 0)
    assert record.komi == data["komi"]
    assert record.margin == data["score"]["black"] - data["score"]["white"]
    assert record.winner is (Color.BLACK if data["winner"] == "black" else Color.WHITE)


def test_load_records_reads_the_generations_in_name_order(fixture_records, tmp_path):
    [record] = load_records(fixture_records, SIZE, [0])
    assert record.generation == 0
    assert load_records(fixture_records, SIZE, [1]) == []
    second = write_changed(record.path, tmp_path, lambda r: None)
    first = second.with_name("000000.json")
    first.write_text(second.read_text())
    second.with_name("notes.txt").write_text("not a record")
    assert [r.path for r in load_records(tmp_path, SIZE, [0])] == [first, second]


def test_all_samples_concatenates_in_order_and_empties_the_records(
    fixture_record_path, short_record, tmp_path
):
    long = load_record(fixture_record_path, SIZE, 0)
    short = load_record(short_record(tmp_path, SIZE, 0), SIZE, 0)
    records = [long, short, long]
    both = all_samples(records, long.komi)
    parts = [samples(record, long.komi) for record in (long, short, long)]
    assert records == []
    assert both.stones.dtype == np.uint8
    for field in ("stones", "moves_played", "previous_pass", "policies", "values"):
        expected = np.concatenate([getattr(part, field) for part in parts])
        np.testing.assert_array_equal(getattr(both, field), expected)
        assert getattr(both, field).dtype == expected.dtype


def test_baselines_are_the_losses_of_a_uniform_policy_and_of_the_best_constant_value(
    fixture_record_path,
):
    record = load_record(fixture_record_path, SIZE, 0)
    planes = replayed_planes(raw(fixture_record_path))
    result = samples(record, record.komi)
    # each sample's legal-looking actions: the empty points and the pass, each equally likely
    actions = [SIZE**3 - int(plane[0].sum() + plane[1].sum()) + 1 for plane in planes]
    uniform = [
        -float(policy.sum()) * np.log(1 / n)
        for policy, n in zip(result.policies, actions, strict=True)
    ]
    mean = result.values.mean()
    assert result.uniform_policy_loss() == pytest.approx(np.mean(uniform), rel=1e-6)
    assert result.constant_value_loss() == pytest.approx(np.mean((result.values - mean) ** 2))


def _drop_last_visits(record):
    record["visits"].pop()


def _flip_winner(record):
    record["winner"] = "black" if record["winner"] == "white" else "white"


def _stone_on_a_stone(record):
    moves = record["game"]["moves"]
    stones = [move for move in moves if not move.get("pass", False)]
    later = next(i for i, move in enumerate(moves) if i > 1 and not move.get("pass", False))
    moves[later] = {**moves[later], "position": stones[0]["position"]}


def _capture_of_an_empty_point(record):
    index = next(iter(record["game"]["captures"]))
    color = record["game"]["captures"][index][0]["color"]
    empty = {"position": {"x": 1, "y": 1, "z": 1}, "color": color}
    record["game"]["captures"] = {"0": [empty]}


def _unfinished_game(record):
    record["game"]["moves"].pop()
    record["visits"].pop()


def _spread_visits(record):
    """The first move's visits valid but spread, one per action from action 0 up, for a change
    to break one pair of them."""
    record["visits"][0] = [[action, 1] for action in range(record["simulations"])]


def _action_out_of_range(record):
    _spread_visits(record)
    record["visits"][0][-1][0] = SIZE**3 + 1


def _negative_action(record):
    _spread_visits(record)
    record["visits"][0][0][0] = -1


def _duplicate_action(record):
    _spread_visits(record)
    record["visits"][0][1][0] = 0


def _unsorted_actions(record):
    _spread_visits(record)
    pairs = record["visits"][0]
    pairs[0], pairs[1] = pairs[1], pairs[0]


def _fractional_action(record):
    _spread_visits(record)
    record["visits"][0][1][0] = 1.0


def _no_visits(record):
    _spread_visits(record)
    record["visits"][0].append([SIZE**3, 0])


def _negative_visits(record):
    _spread_visits(record)
    pairs = record["visits"][0]
    pairs[0][1], pairs[1][1] = -1, 3


def _fractional_visits(record):
    _spread_visits(record)
    pairs = record["visits"][0]
    pairs[0][1], pairs[1][1] = 0.5, 1.5


def _visits_off_the_simulations(record):
    record["simulations"] += 1


def _no_simulations(record):
    record["simulations"] = 0
    record["visits"] = [[] for _ in record["visits"]]


def _policies_instead_of_visits(record):
    record["policies"] = visit_shares(record).tolist()
    record.pop("visits")


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r.update(contract_version=3),
        lambda r: r.update(contract_version=0),
        lambda r: r.update(contract_version=True),
        lambda r: r.update(contract_version=2.0),
        lambda r: r.update(size=7),
        lambda r: r.update(generation=1),
        lambda r: r.update(scoring_rule="territory"),
        lambda r: r.update(komi=0.5),
        lambda r: r.pop("winner"),
        _drop_last_visits,
        _flip_winner,
        _stone_on_a_stone,
        _capture_of_an_empty_point,
        _unfinished_game,
        _action_out_of_range,
        _negative_action,
        _duplicate_action,
        _unsorted_actions,
        _fractional_action,
        _no_visits,
        _negative_visits,
        _fractional_visits,
        _visits_off_the_simulations,
        _no_simulations,
        _policies_instead_of_visits,
    ],
)
def test_invalid_record_names_its_path(fixture_record_path, tmp_path, change):
    path = write_changed(fixture_record_path, tmp_path, change)
    with pytest.raises(RecordError, match=str(path)):
        load_record(path, SIZE, 0)


def _drop_last_policy(record):
    record["policies"].pop()


def _unfinished_v1_game(record):
    record["game"]["moves"].pop()
    record["policies"].pop()


def _negative_share(record):
    record["policies"][0][0] = -1.0


def _half_policy(record):
    record["policies"][0] = [share / 2 for share in record["policies"][0]]


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r.update(contract_version=3),
        _drop_last_policy,
        _unfinished_v1_game,
        _negative_share,
        _half_policy,
        lambda r: r.pop("policies"),
    ],
)
def test_invalid_version_1_record_names_its_path(fixture_v1_record_path, tmp_path, change):
    path = write_changed(fixture_v1_record_path, tmp_path, change)
    with pytest.raises(RecordError, match=str(path)):
        load_record(path, SIZE, 0)


def test_unreadable_record(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{")
    with pytest.raises(RecordError, match=str(path)):
        load_record(path, SIZE, 0)


@pytest.mark.parametrize(
    "margins, komi",
    [
        ([3], 3.5),
        ([1, 3, 5], 3.5),
        ([3, 4], 3.5),
        ([2, 3, 4, 5], 3.5),
        ([200], 124.5),
        ([-3], -2.5),
        ([-3, -4], -3.5),
        ([-200], -124.5),
        ([125], 124.5),
        # a mode at the median: 2.5 to 4.5 give Black 4 of 6, 5.5 only 1 of 6
        ([1, 2, 5, 5, 5, 9], 4.5),
        # 0.5 gives Black 2 of 3 and 1.5 to 9.5 give 1 of 3: the nearest the median 1, the higher
        ([0, 1, 10], 1.5),
    ],
)
def test_komi_refit(margins, komi):
    assert refit_komi(margins, SIZE) == komi


# The Black-minus-White margins of the 400 size-7 records of generation 0 played by 0.7.64, with
# their counts: the median is 5, at which a median refit gave 5.5.
# fmt: off
SIZE_7_MARGINS = {
    -19: 1, -16: 1, -14: 1, -13: 1, -12: 2, -11: 2, -10: 2, -9: 1, -8: 6, -7: 1, -6: 4, -5: 7,
    -4: 8, -3: 17, -2: 16, -1: 21, 0: 32, 1: 27, 2: 17, 3: 16, 4: 11, 5: 62, 6: 32, 7: 19, 8: 20,
    9: 13, 10: 11, 11: 13, 12: 7, 13: 6, 14: 1, 15: 6, 16: 1, 17: 1, 18: 4, 19: 3, 20: 1, 23: 2,
    24: 1, 27: 2, 32: 1,
}
# fmt: on


def test_komi_refit_by_blacks_win_share():
    margins = [margin for margin, count in SIZE_7_MARGINS.items() for _ in range(count)]
    assert len(margins) == 400
    assert statistics.median(margins) == 5
    # Black wins 51.5% at 4.5 and 36% at 5.5
    assert sum(margin > 4.5 for margin in margins) == 206
    assert sum(margin > 5.5 for margin in margins) == 144
    assert refit_komi(margins, 7) == 4.5


def test_komi_refit_needs_margins():
    with pytest.raises(ValueError):
        refit_komi([], SIZE)
