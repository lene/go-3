"""The komi of a promotion match, at which Black and White should win about equally often.

Training refits a model's komi from self-play, whose searches have noise at the root. Matches have
none, and on size 9 White won 88% of their games at a komi that split self-play evenly, so that a
match measured the colour more than the strength. The komi of a match is therefore fitted to the
games of the match before it, with the refit of training (`records.refit_komi`): the log line of
each match has the margins of its games. It is fixed before the match, since the match stops once
its wins and losses decide it.
"""

from pathlib import Path

from go3d_training.encoding import point_count
from go3d_training.records import refit_komi
from go3d_training.state import PROGRESS_FILE
from go3d_training.store import candidate_dir, json_lines, match_log_path


def match_komi(models: Path, size: int, generation: int, first: float | None) -> float | None:
    """The komi of the next match of the candidate for `generation`, None for the candidate's.

    A match that was interrupted goes on at its own: that of the games it finished. A new one gets
    the komi fitted to the newest match with margins, and `first` as long as there is none. A
    ValueError names a progress file whose komi is not one: it goes into a command line."""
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
        # no margins before 0.8.8
        if margins := line.get("margins"):
            return refit_komi(margins, size)
    return first


def is_komi(komi: float, size: int) -> bool:
    """Whether `komi` is valid on `size`: a half-integer within the points (`Komi.scala`)."""
    return komi % 1 == 0.5 and abs(komi) < point_count(size)
