"""The bot series of a promoted generation: a short test match against each of a fixed set of
`SetStrategy` bots, which measures how strong the generation is (story 21).

The series is derived from the test log `<store>/<size>/tests.jsonl`, like the loop's steps are
derived from the store: a generation has played a bot once a line of the test log names the
generation as `player` and the bot as the strategy of its `opponent`. Nothing is kept apart from
the log, and an interrupted match logs nothing (`docs/model-contract.md`, The test log), so it is
played again.

Locally nothing plays by itself, since the machine is used for other work: the dashboard offers
the series for the newest generation that has not played it (`offer`) and plays it when the user
starts it. Once the newest generation that has played the series won `SATURATION` of its games
against every bot, the models trounce the bots and the series tells no more: it is not offered
for later generations (`saturated`); the Test match panel still starts any match by hand.
"""

import contextlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from go3d_training.store import test_log_path

# the bots of the series, weakest first, spread over the ratings that generation 0 of size 5
# measured for all eight bots (20 games each at 100 simulations, so about 100 points of noise):
# maximizeDistance -391, closestToStarPoints -202, onStarPoints -159, random -84,
# closestToCenter -50, maximizeOwnLiberties and minimizeOpponentLiberties +50, prioritiseCapture
# +202. Generation 28 of size 5 won all 20 games against each of the eight, so a trained
# generation soon tells no more (`SATURATION`).
BOTS = ("maximizeDistance", "random", "prioritiseCapture")
GAMES = 10
SIMULATIONS = 100
# the share of its games that a generation wins against every bot of the series, from which on
# the series is not offered for later generations
SATURATION = 0.9


def test_lines(models: Path, size: int) -> list[dict[str, Any]]:
    """The lines of the size's test log; a line that is not a JSON object, such as a last line
    being written, is left out."""
    path = test_log_path(models, size)
    found: list[dict[str, Any]] = []
    for text in path.read_text().splitlines() if path.is_file() else []:
        with contextlib.suppress(ValueError):
            value = json.loads(text)
            if isinstance(value, dict):
                found.append(value)
    return found


def bot_lines(tests: Sequence[dict[str, Any]], generation: int, bot: str) -> list[dict[str, Any]]:
    """The lines of the test log of `generation` against the bot `bot` (alone)."""
    return [
        line
        for line in tests
        if line.get("player") == generation
        and isinstance(line.get("opponent"), dict)
        and line["opponent"].get("strategy") == bot
    ]


def missing(
    tests: Sequence[dict[str, Any]], generation: int, bots: Sequence[str] = BOTS
) -> list[str]:
    """The bots of the series that `generation` has not played yet."""
    return [bot for bot in bots if not bot_lines(tests, generation, bot)]


def win_rate(lines: Sequence[dict[str, Any]]) -> float | None:
    """The share of the games that the lines' player won, None if they have no game."""
    wins = sum(line["wins"] for line in lines if _count(line.get("wins"), line.get("games")))
    games = sum(line["games"] for line in lines if _count(line.get("wins"), line.get("games")))
    return wins / games if games else None


def _count(wins: Any, games: Any) -> bool:
    return isinstance(wins, int) and isinstance(games, int) and 0 <= wins <= games


def bot_win_rate(tests: Sequence[dict[str, Any]], generation: int) -> float | None:
    """The share of its games against any bot that `generation` won, None if it played none."""
    lines = [
        line
        for line in tests
        if line.get("player") == generation
        and isinstance(line.get("opponent"), dict)
        and isinstance(line["opponent"].get("strategy"), str)
    ]
    return win_rate(lines)


def saturated(
    tests: Sequence[dict[str, Any]], generations: Sequence[int], bots: Sequence[str] = BOTS
) -> bool:
    """Whether the newest generation that played the whole series won `SATURATION` of its games
    against every bot."""
    for generation in sorted(generations, reverse=True):
        if missing(tests, generation, bots):
            continue
        rates = [win_rate(bot_lines(tests, generation, bot)) for bot in bots]
        return all(rate is not None and rate >= SATURATION for rate in rates)
    return False


def offer(
    tests: Sequence[dict[str, Any]], generations: Sequence[int], bots: Sequence[str] = BOTS
) -> int | None:
    """The generation to offer the series for: the newest local one after generation 0 that has
    not played every bot, if the models do not trounce the bots already."""
    if saturated(tests, generations, bots):
        return None
    newest = max((generation for generation in generations if generation > 0), default=None)
    if newest is None or not missing(tests, newest, bots):
        return None
    return newest


def view(tests: Sequence[dict[str, Any]], generations: Sequence[int]) -> dict[str, Any]:
    """What the generations panel shows of the series of a size: the bots, the match settings,
    whether the size is saturated, and the generation it offers the series for, if any."""
    return {
        "bots": list(BOTS),
        "games": GAMES,
        "simulations": SIMULATIONS,
        "saturation": SATURATION,
        "saturated": saturated(tests, generations),
        "offer": offer(tests, generations),
    }
