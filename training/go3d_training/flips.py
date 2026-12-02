"""The flip rate of self-play records: how often adding the captures changes the winner.

A game flips when its winner by area (stones plus territory) and its winner by area plus the
stones each side captured differ, both at the komi of the game: the definition of the rules
probe (`go3d.probe.GameResult.flips`). The probe kept area scoring with flip rates below its
stop rule, which fires at a flip rate of at least 10% of the games of a size, pooled
(`go3d.probe.StopRule`). The flip rate rose with the size, so it is checked again on self-play.

Run from `training/`, `flip-rate --size 9 ../selfplay/9/0` counts the games and the flips of the
records in `../selfplay/9/0/`. More directories are pooled into one count.
"""

import argparse
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from go3d_training.encoding import Color
from go3d_training.export import ERROR_EXIT_CODE
from go3d_training.records import RECORD_SUFFIX, Record, RecordError, load_record, winner
from go3d_training.train import TRAINING_SIZES

STOP_RULE_PERCENT = 10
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


def flips(record: Record) -> bool:
    """Whether adding the captures to the area changes the winner at the komi of the game."""
    black = record.black_score + record.captured_by(Color.BLACK)
    white = record.white_score + record.captured_by(Color.WHITE)
    return record.winner_at(record.komi) is not winner(black, white, record.komi)


def flip_rate(records: Iterable[Record]) -> FlipRate:
    """The games of `records` and how many of them flipped."""
    flipped = [flips(record) for record in records]
    return FlipRate(games=len(flipped), flips=sum(flipped))


def directory_records(directories: Sequence[Path], size: int) -> Iterator[Record]:
    """The records in `directories`, of any generation, one at a time, in name order per
    directory; a record of another size or contract version is a RecordError that names it."""
    for directory in directories:
        if not directory.is_dir():
            raise RecordError(f"{directory} is not a directory of self-play records")
        paths = sorted(path for path in directory.iterdir() if path.suffix == RECORD_SUFFIX)
        for path in paths:
            yield load_record(path, size, generation=None)


def report(rate: FlipRate, size: int) -> str:
    """The flip rate of `size`, against the stop rule."""
    games = f"size {size}: {rate.flips} of {rate.games} games flip"
    percent = f"{rate.percent:.{PERCENT_DIGITS}f}%"
    side, fires = ("at least", "fires") if rate.stop_rule_fires else ("below", "does not fire")
    return f"{games}, {percent}: {side} {STOP_RULE_PERCENT}%, the stop rule {fires}"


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
        rate = flip_rate(directory_records(args.directories, args.size))
    except RecordError as error:
        parser.exit(ERROR_EXIT_CODE, f"{PROGRAM}: error: {error}\n")
    if rate.games == 0:
        directories = ", ".join(map(str, args.directories))
        parser.exit(ERROR_EXIT_CODE, f"{PROGRAM}: error: no records in {directories}\n")
    print(report(rate, args.size))


if __name__ == "__main__":
    main()
