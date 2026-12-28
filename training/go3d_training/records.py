"""The self-play records of `SelfPlay` (docs/self-play-records.md), as training samples.

A record gives one sample per move `i`: the planes of the position before move `i`, the policy
of move `i`, and `z`, +1 if the player to move there wins at the komi of the model being
trained, else -1. The position is rebuilt from the `moves` and `captures` of the record's game.
The policy is `policies[i]` in a version-1 record, and the root visits `visits[i]` divided by
their total in a version-2 record, so both versions of a game give the same samples.
"""

import bisect
import json
import statistics
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, fields
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np

from go3d_training.encoding import (
    PLANE_BLACK_TO_MOVE,
    SCORING_RULE,
    Color,
    Point,
    action_count,
    encode_stones,
    expand,
    player_to_move,
    point_count,
)
from go3d_training.store import record_dir

RECORD_SUFFIX = ".json"
# The record versions, apart from the model's contract_version: version 1 stores each move's
# policy, version 2 its root visit counts.
POLICY_RECORD_VERSION = 1
VISITS_RECORD_VERSION = 2
RECORD_VERSIONS = (POLICY_RECORD_VERSION, VISITS_RECORD_VERSION)
POLICY_SUM_TOLERANCE = 1e-6
# the colours as the server writes them
BLACK_SYMBOL, WHITE_SYMBOL = "@", "O"
COLOR_SYMBOLS = {BLACK_SYMBOL: Color.BLACK, WHITE_SYMBOL: Color.WHITE}
WINNER_NAMES = {"black": Color.BLACK, "white": Color.WHITE}
WIN = 1.0
LOSS = -1.0


class RecordError(ValueError):
    """A record that does not follow docs/self-play-records.md."""


@dataclass(frozen=True)
class Record:
    """A self-play game: its moves (a point, or None for a pass) in order, the stones each move
    captured by the index of the move, the stone planes (`encode_stones`) of the position before
    each move, the policy of each move, the winner and the score."""

    path: Path
    size: int
    generation: int
    komi: float
    moves: tuple[Point | None, ...]
    captures: dict[int, tuple[Point, ...]]
    stones: np.ndarray
    policies: np.ndarray
    winner: Color
    black_score: int
    white_score: int

    @property
    def margin(self) -> int:
        """Black's area minus White's, without the komi."""
        return self.black_score - self.white_score

    def winner_at(self, komi: float) -> Color:
        """The winner of the game's areas at `komi`, by `winner` (`Game.winner`): White if its
        area plus the komi beats Black's."""
        return winner(self.black_score, self.white_score, komi)

    def captured_by(self, color: Color) -> int:
        """The stones that `color` captured during the game: those its moves took."""
        return sum(
            len(stones) for index, stones in self.captures.items() if player_to_move(index) is color
        )


def winner(black: int, white: int, komi: float) -> Color:
    """The winner of scores `black` and `white` at `komi`, as `Game.winner`: White if its score
    plus the komi beats Black's."""
    return Color.WHITE if white + komi > black else Color.BLACK


@dataclass(frozen=True)
class Samples:
    """The `n` samples' `stones` `[n, 2, s, s, s]` (`encode_stones`, uint8), `moves_played` and
    `previous_pass` `[n]`, from which `planes` builds the input planes, `policies` `[n, s³ + 1]`
    and `values` `[n]`, float32. The input planes, ten times the size of the stones, are built
    for a batch at a time only.

    `exchanged_values` `[n]` are the values with the colours exchanged: the same stones, played
    by the other colour, so that the komi counts for the other player."""

    stones: np.ndarray
    moves_played: np.ndarray
    previous_pass: np.ndarray
    policies: np.ndarray
    values: np.ndarray
    exchanged_values: np.ndarray

    def __len__(self) -> int:
        return len(self.values)

    def planes(
        self, batch: np.ndarray | slice = slice(None), exchanged: np.ndarray | None = None
    ) -> np.ndarray:
        """The input planes `[b, 5, s, s, s]`, float32, of the samples `batch` (default all),
        with the colours exchanged where `exchanged` `[b]` is true: the stones are the player to
        move's and the opponent's, so only the plane that names the colour changes."""
        planes = expand(self.stones[batch], self.moves_played[batch], self.previous_pass[batch])
        if exchanged is not None:
            planes[exchanged, PLANE_BLACK_TO_MOVE] = 1 - planes[exchanged, PLANE_BLACK_TO_MOVE]
        return planes

    def uniform_policy_loss(self) -> float:
        """The policy loss of a player that knows nothing: every empty point and the pass
        equally likely. It counts the few empty points where a move is illegal."""
        points = self.stones[0, 0].size
        empty = points - self.stones.sum(axis=(1, 2, 3, 4), dtype=np.int64)
        return float(np.mean(np.log(empty + 1)))

    def constant_value_loss(self) -> float:
        """The value loss of the best constant, the mean value: their variance."""
        return float(np.var(self.values, dtype=np.float64))


SAMPLE_FIELDS = tuple(field.name for field in fields(Samples))


@dataclass(frozen=True)
class Position:
    """The stones on the board before a move, and whether the move before was a pass."""

    black: frozenset[Point]
    white: frozenset[Point]
    moves_played: int
    previous_pass: bool

    def stones(self, size: int) -> np.ndarray:
        return encode_stones(size, self.black, self.white, self.moves_played)


def load_record(path: Path, size: int, generation: int | None) -> Record:
    """The record at `path`, which generation `generation` of `size` played (any generation if
    `generation` is None), or a RecordError that names the path."""
    try:
        record = _parse(json.loads(path.read_text()), path, size, generation)
        _check_winner(record)
        return record
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RecordError(f"{path} is not a valid self-play record: {error}") from error


def load_records(records: Path, size: int, generations: Sequence[int]) -> list[Record]:
    """The records of `generations` under `records/<size>/<generation>/`, in name order."""
    return [
        load_record(path, size, generation)
        for generation in generations
        for path in record_paths(records, size, generation)
    ]


def record_paths(records: Path, size: int, generation: int) -> list[Path]:
    directory = record_dir(records, size, generation)
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir() if path.suffix == RECORD_SUFFIX)


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise RecordError(message)


def _parse(data: dict[str, Any], path: Path, size: int, generation: int | None) -> Record:
    versions = " or ".join(str(version) for version in RECORD_VERSIONS)
    version = _whole(data["contract_version"])
    _expect(version in RECORD_VERSIONS, f"contract_version is not {versions}")
    _expect(data["size"] == size and data["game"]["size"] == size, f"size is not {size}")
    if generation is not None:
        _expect(data["generation"] == generation, f"generation is not {generation}")
    _expect(data["scoring_rule"] == SCORING_RULE, f"scoring_rule is not {SCORING_RULE}")
    komi = float(data["komi"])
    _expect(komi == float(data["game"]["komi"]), "komi differs from the komi of the game")
    moves = tuple(_move(move, index, size) for index, move in enumerate(data["game"]["moves"]))
    _expect(_is_over(moves, size), "the game is not over")
    captures = {
        _move_index(key, len(moves)): tuple(_captured(stones, int(key), size))
        for key, stones in data["game"]["captures"].items()
    }
    policies = _policies(data, len(moves), size)
    return Record(
        path=path,
        size=size,
        generation=int(data["generation"]),
        komi=komi,
        moves=moves,
        captures=captures,
        stones=_replay(moves, captures, size),
        policies=policies.astype(np.float32),
        winner=WINNER_NAMES[data["winner"]],
        black_score=int(data["score"]["black"]),
        white_score=int(data["score"]["white"]),
    )


def _color(move: dict[str, Any]) -> Color:
    return COLOR_SYMBOLS[move["color"]["color"]]


def _move(move: dict[str, Any], index: int, size: int) -> Point | None:
    _expect(_color(move) is player_to_move(index), f"move {index} is not of the player to move")
    if move.get("pass") is True:
        return None
    return _point(move, size)


def _point(move: dict[str, Any], size: int) -> Point:
    position = move["position"]
    point = (int(position["x"]), int(position["y"]), int(position["z"]))
    _expect(all(1 <= c <= size for c in point), f"{point} is not on a board of size {size}")
    return point


def _is_over(moves: tuple[Point | None, ...], size: int) -> bool:
    """Whether a game with `moves` is over, as `Game.isOver`: two passes in a row, or size³
    moves."""
    two_passes = len(moves) >= 2 and moves[-1] is None and moves[-2] is None
    return two_passes or len(moves) >= point_count(size)


def _move_index(key: str, move_count: int) -> int:
    index = int(key)
    _expect(0 <= index < move_count, f"captures of move {key}, which was not played")
    return index


def _captured(stones: list[dict[str, Any]], index: int, size: int) -> Iterator[Point]:
    """The stones that move `index` captured: the opponent's of the player who made it."""
    for stone in stones:
        _expect(_color(stone) is player_to_move(index + 1), f"move {index} captured its own stone")
        yield _point(stone, size)


def _policies(data: dict[str, Any], move_count: int, size: int) -> np.ndarray:
    """The policy of each move of the record `data`, float64 `[moves, s³ + 1]`."""
    if data["contract_version"] == POLICY_RECORD_VERSION:
        return _stored_policies(data["policies"], move_count, size)
    return _visit_policies(data["visits"], _whole(data["simulations"]), move_count, size)


def _stored_policies(stored: list[list[float]], move_count: int, size: int) -> np.ndarray:
    """The `policies` of a version-1 record."""
    policies = np.array(stored, dtype=np.float64)
    _expect(policies.shape == (move_count, action_count(size)), "a policy per move is missing")
    _expect(bool((policies >= 0).all()), "a policy has a negative share")
    sums = policies.sum(axis=1)
    _expect(bool(np.allclose(sums, 1.0, atol=POLICY_SUM_TOLERANCE)), "a policy does not sum to 1")
    return policies


def _visit_policies(
    visits: list[list[list[int]]], simulations: int, move_count: int, size: int
) -> np.ndarray:
    """The policies of the `visits` of a version-2 record: per move the visits of each action
    divided by their total, which is `simulations`. The division is in float64 as the JVM's,
    so the policies equal those a version-1 record of the game stores."""
    _expect(simulations > 0, "simulations is not positive")
    _expect(len(visits) == move_count, "there is not one visits list per move")
    policies = np.zeros((move_count, action_count(size)), dtype=np.float64)
    for index, pairs in enumerate(visits):
        actions, counts = _visit_pairs(pairs, index, size)
        _expect(sum(counts) == simulations, f"the visits of move {index} are not {simulations}")
        policies[index, actions] = np.array(counts, dtype=np.float64) / simulations
    return policies


def _visit_pairs(pairs: list[list[int]], index: int, size: int) -> tuple[list[int], list[int]]:
    """The actions and their visits of the `[action, visits]` pairs of move `index`: actions in
    ascending order, each of the action space of `size`, with at least one visit."""
    actions = [_whole(action) for action, _ in pairs]
    counts = [_whole(count) for _, count in pairs]
    ascending = all(earlier < later for earlier, later in pairwise(actions))
    _expect(ascending, f"the actions of move {index} are not in ascending order")
    actions_of_size = action_count(size)
    on_board = all(0 <= action < actions_of_size for action in actions)
    _expect(on_board, f"an action of move {index} is not from 0 to {actions_of_size - 1}")
    _expect(all(count > 0 for count in counts), f"an action of move {index} has no visits")
    return actions, counts


def _whole(value: Any) -> int:
    _expect(type(value) is int, f"{value} is not a whole number")
    return int(value)


def _check_winner(record: Record) -> None:
    winner = record.winner_at(record.komi)
    _expect(record.winner is winner, "the winner does not follow from the score and the komi")


def _replay(
    moves: tuple[Point | None, ...], captures: dict[int, tuple[Point, ...]], size: int
) -> np.ndarray:
    """The stone planes `[n, 2, s, s, s]` of the position before each of the `n` moves; the
    replay checks the stones of every move."""
    return np.stack([position.stones(size) for position in _positions(moves, captures)])


def _positions(
    moves: tuple[Point | None, ...], captures: dict[int, tuple[Point, ...]]
) -> Iterator[Position]:
    """The position before each of `moves`: the empty board with the moves before it played in
    order, each stone placed, then the stones it captured removed."""
    stones: dict[Color, set[Point]] = {Color.BLACK: set(), Color.WHITE: set()}
    for index, move in enumerate(moves):
        previous_pass = index > 0 and moves[index - 1] is None
        black, white = frozenset(stones[Color.BLACK]), frozenset(stones[Color.WHITE])
        yield Position(black, white, index, previous_pass)
        player = player_to_move(index)
        if move is not None:
            occupied = move in stones[Color.BLACK] or move in stones[Color.WHITE]
            _expect(not occupied, f"move {index} is on the stone at {move}")
            stones[player].add(move)
        for stone in captures.get(index, ()):
            _expect(stone in stones[player.opponent()], f"move {index} captured {stone}, no stone")
            stones[player.opponent()].remove(stone)


def samples(record: Record, komi: float) -> Samples:
    """One sample per move of `record`, its value the result at `komi`: the komi of the model
    that is trained on it, which may not be the komi the game was played at."""
    moves = record.moves
    exchanged_winner = winner(record.white_score, record.black_score, komi).opponent()
    return Samples(
        stones=record.stones,
        moves_played=np.arange(len(moves), dtype=np.int32),
        previous_pass=np.array([i > 0 and moves[i - 1] is None for i in range(len(moves))]),
        policies=record.policies,
        values=_values(record.winner_at(komi), len(moves)),
        exchanged_values=_values(exchanged_winner, len(moves)),
    )


def _values(winner: Color, moves: int) -> np.ndarray:
    """The value of the position before each of `moves` moves for the player to move there."""
    values = [WIN if player_to_move(index) is winner else LOSS for index in range(moves)]
    return np.array(values, dtype=np.float32)


def all_samples(records: list[Record], komi: float) -> Samples:
    """The samples at `komi` of every record of `records`, which must not be empty, in order.

    It empties `records`, copying each record into arrays allocated once and dropping it, so
    that its stones are freed once copied and the samples never take their memory twice.
    """
    count = sum(len(record.moves) for record in records)
    first = samples(records[0], komi)
    arrays = {
        field: np.empty((count, *getattr(first, field).shape[1:]), getattr(first, field).dtype)
        for field in SAMPLE_FIELDS
    }
    del first
    end = count
    while records:
        part = samples(records.pop(), komi)
        start = end - len(part)
        for field in SAMPLE_FIELDS:
            arrays[field][start:end] = getattr(part, field)
        end = start
    return Samples(**arrays)


def refit_komi(margins: Sequence[int], size: int) -> float:
    """The komi at which Black wins the share of the games of Black-minus-White `margins` nearest
    50%: a half-integer within the valid komi of `size`, of magnitude at most size³ - 0.5
    (`Komi.scala`). Black wins a game at komi `k` if its margin is above `k`. Among the komis
    equally near 50%, the one nearest the median margin, and the higher one if still tied, which
    gives the half-integer nearest the median whenever some komi splits the games 50/50."""
    if not margins:
        raise ValueError("no margins to refit the komi from")
    ordered = sorted(margins)
    median = statistics.median(ordered)
    points = point_count(size)

    def black_wins(komi: float) -> int:
        return len(ordered) - bisect.bisect_right(ordered, komi)

    def preference(komi: float) -> tuple[int, float, float]:
        return abs(2 * black_wins(komi) - len(ordered)), abs(komi - median), -komi

    return min((k + 0.5 for k in range(-points, points)), key=preference)
