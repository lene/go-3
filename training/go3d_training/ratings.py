"""Ratings of the players of a board size: a Bradley-Terry fit on the Elo scale.

Player `i` beats player `j` with the probability `1 / (1 + 10 ** ((r_j - r_i) / 400))`, and the
ratings `r` are the maximum-likelihood fit to every game result given, made again on every call.
One player, generation 0, is the anchor at 0. Each pair of players that met also counts one
virtual drawn game, half a win each way, so that a player that won or lost all its games still
has a finite rating; against the 100 games of a promotion match it hardly moves the fit. A player
with no game, or whose games do not connect it to the anchor, gets no rating; the anchor always
has its 0.

The fit is the MM algorithm of Hunter (2004, "MM algorithms for generalized Bradley-Terry
models"), on the strengths `gamma = 10 ** (r / 400)`.
"""

import math
from collections import defaultdict
from collections.abc import Hashable, Iterable
from dataclasses import dataclass

ELO_SCALE = 400.0
# the wins that each side of a pair that met gets on top of its own: one drawn game between them
VIRTUAL_WINS = 0.5
MAX_ITERATIONS = 100_000
# the fit stops once no strength changes by more than this factor in an iteration
TOLERANCE = 1e-10


@dataclass(frozen=True)
class Result:
    """`player` won `wins` of the `games` it played against `opponent`."""

    player: Hashable
    opponent: Hashable
    wins: float
    games: float


def fit(results: Iterable[Result], anchor: Hashable) -> dict[Hashable, float]:
    """The ratings of the players connected to `anchor` by the games of `results`, the anchor at
    0. A result without games, or of a player against itself, does not count."""
    games: dict[frozenset[Hashable], float] = defaultdict(float)
    wins: dict[Hashable, float] = defaultdict(float)
    for result in results:
        if result.games <= 0 or result.player == result.opponent:
            continue
        games[frozenset((result.player, result.opponent))] += result.games
        wins[result.player] += result.wins
        wins[result.opponent] += result.games - result.wins
    players = _connected(anchor, games.keys())
    met = {pair: count + 2 * VIRTUAL_WINS for pair, count in games.items() if pair <= players}
    for pair in met:
        for player in pair:
            wins[player] += VIRTUAL_WINS
    strengths = _strengths(players, met, wins, anchor)
    return {player: ELO_SCALE * math.log10(strength) for player, strength in strengths.items()}


def _connected(anchor: Hashable, pairs: Iterable[frozenset[Hashable]]) -> set[Hashable]:
    """The players that a chain of pairs links to `anchor`, the anchor among them."""
    neighbours: dict[Hashable, set[Hashable]] = defaultdict(set)
    for pair in pairs:
        for player in pair:
            neighbours[player] |= pair - {player}
    found, frontier = {anchor}, [anchor]
    while frontier:
        player = frontier.pop()
        new = neighbours[player] - found
        found |= new
        frontier.extend(new)
    return found


def _strengths(
    players: set[Hashable],
    games: dict[frozenset[Hashable], float],
    wins: dict[Hashable, float],
    anchor: Hashable,
) -> dict[Hashable, float]:
    """The strengths of the fit, the anchor's 1."""
    strength = dict.fromkeys(players, 1.0)
    opponents: dict[Hashable, list[tuple[Hashable, float]]] = defaultdict(list)
    for pair, count in games.items():
        first, second = tuple(pair)
        opponents[first].append((second, count))
        opponents[second].append((first, count))
    for _ in range(MAX_ITERATIONS):
        updated = {
            player: wins[player]
            / sum(count / (strength[player] + strength[other]) for other, count in met)
            if (met := opponents[player])
            else 1.0
            for player in players
        }
        scale = updated[anchor]
        updated = {player: value / scale for player, value in updated.items()}
        change = max(abs(math.log(updated[p] / strength[p])) for p in players)
        strength = updated
        if change < TOLERANCE:
            break
    return strength
