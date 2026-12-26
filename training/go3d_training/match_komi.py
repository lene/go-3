"""The komi of a promotion match, at which Black and White should win about equally often.

Training refits a model's komi from self-play, whose searches have noise at the root. Matches have
none, and on size 9 White won 88% of their games at a komi that split self-play evenly, so that a
match measured the colour more than the strength. The komi of a match is therefore fitted to the
games of the match before it: the log line of each match has the margins of its games. It is fixed
before the match, since the match stops once its wins and losses decide it.
"""

import math
import statistics
from collections.abc import Sequence
from pathlib import Path

from go3d_training.encoding import point_count
from go3d_training.state import PROGRESS_FILE
from go3d_training.store import candidate_dir, json_lines, match_log_path

# the margins of each colour that a fit needs: with 5 in all a third of the fits were more than 5
# points off in a simulation, with 30 in all 3% (margins with a standard deviation of 10)
LEAST_MARGINS = 15


def match_komi(models: Path, size: int, generation: int, first: float | None) -> float | None:
    """The komi of the next match of the candidate for `generation`, None for the candidate's.

    A match that was interrupted goes on at its own: that of the games it finished. A new one gets
    the komi fitted to the newest match with enough margins, and `first` as long as there is none.
    A ValueError names a progress file whose komi is not one: it goes into a command line."""
    path = candidate_dir(models, size, generation) / PROGRESS_FILE
    if finished := json_lines(path):
        # no komi in the lines before 0.8.8, when every match was played at the candidate's
        komi = finished[0].get("komi")
        if komi is None:
            return None
        if not isinstance(komi, float) or not is_komi(komi, size):
            raise ValueError(f"{path} has no komi of size {size}: {komi!r}")
        return komi
    for line in reversed(json_lines(match_log_path(models, size))):
        # none before 0.8.8, and few in a match that an older version began
        as_black, as_white = line.get("margins_as_black", []), line.get("margins_as_white", [])
        if min(len(as_black), len(as_white)) >= LEAST_MARGINS:
            return fair_komi(as_black, as_white, size)
    return first


def fair_komi(as_black: Sequence[int], as_white: Sequence[int], size: int) -> float:
    """The half-integer midway between the median margins (Black minus White) of the games that
    the candidate played as Black and as White. Its strength moves the two apart, and the middle
    stays: a komi fitted to all margins together would land at one of them if the candidate won
    nearly every game and one colour had a game more."""
    middle = (statistics.median(as_black) + statistics.median(as_white)) / 2
    largest = point_count(size) - 0.5
    return min(max(math.floor(middle) + 0.5, -largest), largest)


def is_komi(komi: float, size: int) -> bool:
    """Whether `komi` is valid on `size`: a half-integer within the points (`Komi.scala`)."""
    half = (2 * komi).is_integer() and not komi.is_integer()
    return half and abs(komi) < point_count(size)
