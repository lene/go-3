# Self-play records

What `SelfPlay` (`engine/src/main/scala/go3d/engine/SelfPlay.scala`) writes for training: one
JSON file per game, `<out>/<size>/<generation>/<game id>.json` (`selfplay/` by default,
git-ignored). The game id is six base-62 characters, a valid game id of the server. Coordinates,
actions and the board size `s` are those of the [model contract](model-contract.md).

## Fields

One JSON object per file:

| Field | Type | Content |
|---|---|---|
| `contract_version` | integer | the record version, `2` ([Versions](#versions)) |
| `size` | integer | the board size `s`, e.g. `5` |
| `generation` | integer | the model generation that played both sides |
| `komi` | number | the komi of the game, added to White's score: the komi of the model's metadata |
| `scoring_rule` | string | `area`: stones plus territory, no captures |
| `simulations` | integer | search simulations per move |
| `seed` | integer | the 64-bit seed of the game's random generator (it may not fit a double) |
| `game` | object | the game as the server stores it (see below) |
| `visits` | array | the root visits of the search at each move (see below) |
| `winner` | string | `black` or `white`, at the komi of the game |
| `score` | object | `{"black": b, "white": w}`: stones plus territory, without the komi |

White wins when `w + komi > b`. The komi is a half-integer, so there is no draw.

### `game`

The JSON of the Scala `Game`, as in the server's save files, so a record replays through
`Game` (`go3d.server.decodeGame`) and the viewer:

- `size`, `komi`;
- `moves`: the moves in order. A stone is `{"position": {"x": 3, "y": 3, "z": 3}, "color":
  {"color": "@"}}`, a pass `{"pass": true, "color": {"color": "O"}}`. `@` is Black and `O` is
  White; Black moves first and the colours alternate, passes included;
- `captures`: an object from the index of a move in `moves` (a string key, from 0) to the stones
  that move captured, each as a stone move with the colour of the captured stone. A move that
  captured nothing has no key;
- `goban`: the final board.

The position before move `i` is the empty board with moves `0` to `i - 1` played in order:
place each stone, then remove the stones in `captures[str(j)]` of that move `j`. The game ends
after two passes in a row or after `s³` moves.

### `visits`

`visits[i]` is the list of `[action, visits]` pairs of the root of the search that chose move
`i`: every action with at least one visit, by ascending action, in the action order of the model
contract (point `(x, y, z)` is `((x - 1) · s + (y - 1)) · s + (z - 1)`, a pass is `s³`). Every
simulation follows one edge of the root, so the visits of a move add up to `simulations`. An
illegal action is never listed, since the search never visits it: training needs no legality
information. A pass that the search does not offer is not listed either (see [How the games are
played](#how-the-games-are-played)).

The policy to learn at the position before move `i` is each action's visits divided by
`simulations` (computed in float64, then stored as float32), 0 for an action that is not listed.
Training refuses a record whose action is outside `0` to `s³`, listed twice or out of order,
whose visits are not a positive integer, whose visits of a move do not add up to `simulations`,
or which has not one list per move.

The value target of that position is the result at the komi of the model being trained, seen
from the player to move there (Black when `i` is even): Black wins if `score.black > score.white
+ komi`. That komi is refitted for each generation, so it may not be the komi of the record and
its `winner`. Training uses half the positions with the colours exchanged; there the player who was
White wins if `score.white > score.black + komi`.

The committed record `engine/src/test/resources/selfplay/5/0/<game id>.json` pins this format:
`TestSelfPlay` checks that the writer still writes it, and the training tests read it. After a
format change on purpose, move it to `selfplay-v<old version>/` if training is to keep reading
the old version, and write it again from the repository root:

```bash
echo 'go3d.engine.SelfPlay.run(go3d.engine.SelfPlayOptions(5, 0, 1, 6, go3d.engine.fixtureRecordSeed, 1, "", "engine/src/test/resources/selfplay", go3d.engine.Device.Cpu, resume = false), go3d.engine.fixtureRecordEvaluator, 4.5)' | sbt engine/Test/console
```

## Versions

The record version is the record format's own, apart from the model contract's
`contract_version` in the ONNX metadata, which stays 1, so the generations already exported keep
loading. Training reads both record versions, so records written before 0.7.70 stay usable
without conversion; any other version is refused.

| Version | Written by | Per move |
|---|---|---|
| 1 | up to 0.7.69 | `policies`: `s³ + 1` numbers, each action's share of the root visits |
| 2 | from 0.7.70 | `visits`, as above |

For the same game the two give the same samples: `visits / simulations` equals the stored
policy exactly. Version 2 is the smaller: a size-9 game of generation 0 took 2,214,989 bytes as
version 1, and one written as version 2 takes 383,518 bytes. The committed fixture game takes
79,585 bytes as version 1 and 12,052 bytes as version 2.
`engine/src/test/resources/selfplay-v1/5/0/` keeps the fixture game as a version-1 record for the
training tests.

## Unfinished games

While a game is played, its moves are in `<out>/<size>/<generation>/<game id>.moves.jsonl`, which is
deleted once the record is written. `SelfPlay --resume` goes on from the last saved move, so a
host that AWS reclaims loses the move it was searching, not the game. Training reads only the
`.json` files. The games of a promotion match have the same file
([model-contract.md](model-contract.md), Storage).

The first line holds the settings of the game, `size`, `komi`, `simulations` and `seed`; each
further line is a move:

| Key | Value |
|---|---|
| `action` | the action played, in the action order of the model contract |
| `visits` | the root visits of its search, as in [`visits`](#visits); empty in a match |

A last line without its line end is dropped. If the file has other settings than the run or does not
replay, the game starts again, and the run prints why. The state of the random generator is not
saved: the moves after an interruption draw from a generator seeded with the game's seed and the
number of moves played, so such a game is not move for move the one that a single run would have
played. Its record looks like any other.

## How the games are played

Both sides are the same generation, from an empty board at the komi of its metadata. Each move
runs `simulations` PUCT simulations of `Search` with Dirichlet noise on the root priors (α = 10 /
the number of actions the search offers, weight ε = 0.25). The first `s³ / 8` moves (15 on size
5) are drawn in proportion to the root visits; the later ones are the most visited. The search
offers a pass only in reply to a pass, or when every legal stone move fills one of the player's
own single-point eyes, so a game is a fill-up that ends on a settled board or at `s³` moves. A
position whose game is over is scored exactly by `Game`, and dead stones count for their owner,
as in `Game.score`. The same seed and options give the same records with `--parallel 1` on the CPU.

## Example

Size 5, shortened:

```json
{
  "contract_version": 2, "size": 5, "generation": 0, "komi": 4.5, "scoring_rule": "area",
  "simulations": 200, "seed": 6506741267517474185,
  "game": {"size": 5, "goban": {"size": 5, "stones": ["..."]},
           "moves": [{"position": {"x": 5, "y": 2, "z": 2}, "color": {"color": "@"}}, "..."],
           "captures": {}, "komi": 4.5},
  "visits": [[[3, 1], [17, 12], [62, 180], "..."], "..."],
  "winner": "white", "score": {"black": 35, "white": 34}
}
```
