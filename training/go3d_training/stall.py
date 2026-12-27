"""Whether the candidates for a generation have stalled, and the likely causes.

A candidate has stalled once more games with the same recipe are not expected to promote it other
than by luck: at least `MIN_REJECTIONS` candidates that were trained with the recipe in use
(`common.RECIPES`) lost their matches, and the one-sided 95% upper bound of the share of games that
they won together is below the threshold. Rejections of an earlier recipe do not count.

The diagnosis names the causes that the numbers point to; it changes nothing. This module imports
nothing heavy: the loop and the dashboard use it.
"""

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from go3d_training import series
from go3d_training.common import FLAT, RECIPES, Recipe
from go3d_training.records import record_paths
from go3d_training.store import (
    METRICS_FILE_NAME,
    json_lines,
    match_log_path,
    rejected_attempts,
    rejected_dir,
)

MIN_REJECTIONS = 3
ONE_SIDED_95 = 1.645  # standard errors
# A gain below these is next to nothing. The policy gain was about 0.9 on size 5, 0.4 on size 7,
# and on size 9 0.00 with its first recipe, which stalled, and 0.09 with the one that ended that.
LEAST_POLICY_GAIN = 0.05
LEAST_VALUE_GAIN = 0.05
# openings: the first moves of the newest games, of which at least this share should be distinct
OPENING_MOVES = 6
OPENING_GAMES = 100
LEAST_DISTINCT_OPENINGS = 0.5
# the match of the best rejected candidate against its grandparent
CYCLE_GAMES = 100


@dataclass(frozen=True)
class Rejection:
    """A lost match of a candidate that was trained with the recipe in use, and its
    `training.json`. A match stops once it is decided: `threshold` is that for the `games` played,
    not for those planned."""

    attempt: int
    wins: int
    games: int
    threshold: float
    metrics: dict[str, Any]


def upper_bound(wins: int, games: int) -> float:
    """The one-sided 95% upper bound of the chance to win a game."""
    share = wins / games
    return share + ONE_SIDED_95 * math.sqrt(share * (1 - share) / games)


def stalled(rejections: Sequence[Rejection]) -> bool:
    if len(rejections) < MIN_REJECTIONS:
        return False
    games = sum(rejection.games for rejection in rejections)
    threshold = sum(rejection.threshold for rejection in rejections) / games
    return upper_bound(sum(rejection.wins for rejection in rejections), games) < threshold


def rejections_of(models: Path, size: int, generation: int) -> list[Rejection]:
    """The rejections of the candidates for `generation` that count, in order. One whose match
    line or recipe is not known does not."""
    lines = {
        line.get("attempt"): line
        for line in json_lines(match_log_path(models, size))
        if line.get("generation") == generation
    }
    found = []
    for attempt in rejected_attempts(models, size, generation):
        line = lines.get(attempt, {})
        wins, games, threshold = (line.get(key) for key in ("candidate_wins", "games", "threshold"))
        path = rejected_dir(models, size, generation, attempt) / METRICS_FILE_NAME
        # one JSON object over several lines, not a log
        metrics = json.loads(path.read_text()) if path.is_file() else {}
        if isinstance(wins, int) and isinstance(games, int) and isinstance(threshold, int):
            if in_use(size, metrics):
                # not in the lines before 0.8.6, when every match played all its games
                planned = line.get("planned_games", games)
                found.append(Rejection(attempt, wins, games, threshold * games / planned, metrics))
    return found


def in_use(size: int, metrics: dict[str, Any]) -> bool:
    """Whether the recipe of a `training.json` is the one that the size trains with now."""
    recipe = RECIPES.get(size, Recipe())
    return (
        metrics.get("learning_rate") == recipe.learning_rate
        and metrics.get("value_weight", 1.0) == recipe.value_weight
        and (recipe.policy_head is None or metrics.get("policy_head", FLAT) == recipe.policy_head)
    )


def gain(metrics: dict[str, Any], baseline: str, loss: str) -> float | None:
    """How far the kept epoch's held-out `loss` of a `training.json` is below its `baseline`,
    the loss of a network that knows nothing; None if either was not measured."""
    kept = metrics.get("best_epoch")
    for epoch in metrics.get("losses") or []:
        if isinstance(epoch, dict) and epoch.get("epoch") == kept:
            worst, reached = metrics.get(baseline), epoch.get(loss)
            if isinstance(worst, int | float) and isinstance(reached, int | float):
                return worst - reached
    return None


def cycle_line(models: Path, size: int, generation: int) -> dict[str, Any] | None:
    """The test match of a rejected candidate for `generation` against its grandparent."""
    for line in series.test_lines(models, size):
        rival = line.get("opponent")
        if (line.get("player"), rival) == (generation, {"generation": generation - 2}):
            if isinstance(line.get("attempt"), int):
                return line
    return None


def cycle_match(models: Path, size: int, generation: int) -> int | None:
    """The attempt whose candidate is to play its grandparent, the best of a stall that has not
    played it yet; None if there is nothing to play."""
    if generation < 2 or cycle_line(models, size, generation) is not None:
        return None
    rejections = rejections_of(models, size, generation)
    if not stalled(rejections):
        return None
    return max(rejections, key=lambda rejection: rejection.wins / rejection.games).attempt


def distinct_openings(records: Path, size: int, generation: int) -> float | None:
    """The share of distinct openings among the newest games of `generation`, None without any."""
    openings = []
    for path in record_paths(records, size, generation)[-OPENING_GAMES:]:
        moves = json.loads(path.read_text())["game"]["moves"][:OPENING_MOVES]
        openings.append(json.dumps([move.get("position") for move in moves], sort_keys=True))
    return len(set(openings)) / len(openings) if openings else None


def _mean(values: Sequence[float | None]) -> float | None:
    known = [value for value in values if value is not None]
    return sum(known) / len(known) if known else None


def diagnosis(models: Path, records: Path, size: int, generation: int) -> str:
    """One line on the stall of the candidates for `generation`: their games and the causes."""
    rejections = rejections_of(models, size, generation)
    metrics = [rejection.metrics for rejection in rejections]
    policy = _mean([gain(each, "uniform_policy", "validation_policy") for each in metrics])
    value = _mean([gain(each, "value_baseline", "validation_value") for each in metrics])
    openings = distinct_openings(records, size, generation - 1)
    causes = []
    if policy is not None and policy < LEAST_POLICY_GAIN:
        causes.append(f"the policy learns next to nothing (gain {policy:.3f})")
    if value is not None and value < LEAST_VALUE_GAIN:
        causes.append(f"the value does not hold for games it has not seen (gain {value:.3f})")
    if openings is not None and openings < LEAST_DISTINCT_OPENINGS:
        causes.append(f"self-play repeats itself ({openings:.0%} of the openings are distinct)")
    cycle = cycle_line(models, size, generation)
    if cycle is not None and upper_bound(cycle["wins"], cycle["games"]) < 0.5:
        lost = f"won {cycle['wins']} of {cycle['games']} games against generation {generation - 2}"
        causes.append(f"strength goes in a circle or is forgotten ({lost})")
    wins, games = (sum(getattr(each, name) for each in rejections) for name in ("wins", "games"))
    found = "; ".join(causes) or "none of the known causes, the candidates only equal their parent"
    return (
        f"candidate {generation} won {wins} of {games} games in {len(rejections)} matches with "
        f"this recipe, so more games are not expected to promote it. Causes: {found}"
    )
