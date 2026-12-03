"""The flip rate of self-play records: how often adding the captures changes the winner.

A game flips at a komi when its winner by area (stones plus territory) and its winner by area
plus the stones each side captured differ at that komi: the definition of the rules probe
(`go3d.probe.GameResult.flips`). The probe kept area scoring with flip rates below its stop
rule, which fires at a flip rate of at least 10% of the games of a size, pooled, at the probe's
komi 0.5 (`go3d.probe.StopRule`). The flip rate rose with the size, so it is checked again on
self-play: at komi 0.5 against the stop rule, and at the komi of each game for information.

Run from `training/`, `flip-rate --size 9 ../selfplay/9/0` counts the games and the flips of the
records in `../selfplay/9/0/`. More directories are pooled into one count.
"""

import argparse
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from go3d_training.encoding import Color
from go3d_training.export import ERROR_EXIT_CODE
from go3d_training.records import RECORD_SUFFIX, Record, RecordError, load_record, winner
from go3d_training.train import TRAINING_SIZES

STOP_RULE_PERCENT = 10
PROBE_KOMI = 0.5  # the probe's komi, `Komi.Default`, at which the stop rule is judged
PERCENT_DIGITS = 1
PROGRAM = "flip-rate"


@dataclass(frozen=True)
class FlipRate:
    """`flips` of `games` games flipped."""

    games: int
    flips: int

    @property
    def percent(self) -> float:
        return 100 * self.flips / self.games if self.games else 0.0

    @property
    def stop_rule_fires(self) -> bool:
        """Whether the flips are at least STOP_RULE_PERCENT percent of the games, unrounded."""
        return self.games > 0 and self.flips * 100 >= self.games * STOP_RULE_PERCENT


class FlipRates(NamedTuple):
    """The flip rate at the probe's komi, which the stop rule judges, and at each game's komi."""

    at_probe_komi: FlipRate
    at_game_komi: FlipRate


def flips(record: Record, komi: float) -> bool:
    """Whether adding the captures to the area changes the winner at `komi`."""
    black = record.black_score + record.captured_by(Color.BLACK)
    white = record.white_score + record.captured_by(Color.WHITE)
    return record.winner_at(komi) is not winner(black, white, komi)


def flip_rate(records: Iterable[Record]) -> FlipRates:
    """The games of `records` and how many of them flipped, at the probe's and the game's komi."""
    flipped = [(flips(record, PROBE_KOMI), flips(record, record.komi)) for record in records]
    games = len(flipped)
    return FlipRates(
        at_probe_komi=FlipRate(games, sum(probe for probe, _ in flipped)),
        at_game_komi=FlipRate(games, sum(game for _, game in flipped)),
    )


def directory_records(directories: Sequence[Path], size: int) -> Iterator[Record]:
    """The records in `directories`, of any generation, one at a time, in name order per
    directory; a record of another size or contract version, or a directory without records,
    is a RecordError that names it."""
    for directory in directories:
        if not directory.is_dir():
            raise RecordError(f"{directory} is not a directory of self-play records")
        paths = sorted(path for path in directory.iterdir() if path.suffix == RECORD_SUFFIX)
        if not paths:
            raise RecordError(f"no records in {directory}")
        for path in paths:
            yield load_record(path, size, generation=None)


def _counted(rate: FlipRate) -> str:
    return f"{rate.flips} of {rate.games} games flip, {rate.percent:.{PERCENT_DIGITS}f}%"


def report(rates: FlipRates, size: int) -> str:
    """The flip rates of `size`: at the probe's komi against the stop rule, then at the games'
    komi for information."""
    probe = rates.at_probe_komi
    side, fires = ("at least", "fires") if probe.stop_rule_fires else ("below", "does not fire")
    rule = f"{side} {STOP_RULE_PERCENT}%, the stop rule {fires}"
    first = f"size {size} at komi {PROBE_KOMI}: {_counted(probe)}: {rule}"
    second = f"size {size} at each game's komi: {_counted(rates.at_game_komi)}, for information"
    return f"{first}\n{second}"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Count the games of the self-play records in <directories> whose winner "
        "changes when the captures are added to the area, against the stop rule.",
    )
    sizes = ", ".join(map(str, TRAINING_SIZES))
    parser.add_argument("--size", type=int, required=True, choices=TRAINING_SIZES, help=sizes)
    parser.add_argument("directories", type=Path, nargs="+", help="directories of records")
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        rates = flip_rate(directory_records(args.directories, args.size))
    except RecordError as error:
        parser.exit(ERROR_EXIT_CODE, f"{PROGRAM}: error: {error}\n")
    print(report(rates, args.size))


if __name__ == "__main__":
    main()
