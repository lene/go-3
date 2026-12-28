# Model contract

What a policy-and-value network of the AlphaZero engine sees and what it answers. The Python
training code (`training/go3d_training/`) and the JVM engine must follow it exactly: a mismatch
does not fail, it makes the engine play legal but meaningless moves. This is contract version 1.

There is one network per board size. Coordinates are those of `Position`: x, y and z run from 1
to the board size `s`, and a tensor index is `coordinate - 1`.

## Input

One input, named `board`: a float32 tensor `[batch, 5, s, s, s]`, indexed
`[n, plane, x - 1, y - 1, z - 1]`. The batch axis is dynamic. The tensor is row-major (C order):
the flat offset of a cell is `(((n * 5 + plane) * s + (x - 1)) * s + (y - 1)) * s + (z - 1)`.

Black moves first and the turn alternates, passes included, so the player to move follows from
the number of moves played: Black when it is even, White when it is odd.

| Plane | Content |
|---|---|
| 0 | 1 where the player to move has a stone, else 0 |
| 1 | 1 where the opponent has a stone, else 0 |
| 2 | all ones if Black is to move, all zeros if White is |
| 3 | moves played so far (`Game.moves.length`, passes included) divided by s³, in every cell |
| 4 | all ones if the previous move was a pass, all zeros otherwise (and before the first move) |

There are no other history planes: simple ko depends on history too, but the search masks
illegal moves. Plane 2 is there because the komi favours White, plane 3 because a game that
reaches s³ moves is scored as it stands, so a position's value depends on how many moves are left,
and plane 4 because two passes in a row end the game.
The komi and the scoring rule are not inputs: they are fixed per model (see the metadata).

## Actions

`s³ + 1` actions: 126 on size 5, 344 on size 7, 730 on size 9, 1332 on size 11, 2198 on size 13.

- A stone at `(x, y, z)` is action `((x - 1) * s + (y - 1)) * s + (z - 1)`.
- A pass is action `s³`.

The inverse, for an action `a < s³`: `z = a % s + 1`, `y = (a / s) % s + 1`, `x = a / s² + 1`
(integer division).

## Outputs

- `policy`, float32 `[batch, s³ + 1]`: logits in the action order above. There is no softmax and
  no legality mask; the search masks the illegal actions and a pass it does not offer, and
  normalises the rest.
- `value`, float32 `[batch, 1]`: in [-1, 1] (tanh), the expected result for the player to move,
  +1 a win and -1 a loss at the komi of the metadata. The search negates it one ply up.

## Metadata

The ONNX model's `metadata_props`, all strings:

| Key | Value |
|---|---|
| `contract_version` | `1` |
| `board_size` | `s`, e.g. `5` |
| `generation` | the generation number, `0` for the untrained network |
| `scoring_rule` | `area` (stones plus territory, no captures) |
| `komi` | the komi the model was made under, `4.5` for generation 0 |
| `input_planes` | `5` |
| `actions` | `s³ + 1`, e.g. `126` |
| `blocks` | residual blocks in the tower, default `6` |
| `channels` | channels of the tower, default `64` |

The JVM side should refuse a model whose `contract_version`, `board_size`, `input_planes` or
`actions` is not what it expects.

The `contract_version` of a self-play record is the record format's version, not this one: a
record of version 2 stores root visits, the model contract stays at version 1
([self-play-records.md](self-play-records.md#versions)).

The value assumes the `komi` and `scoring_rule` of the metadata. A game with another komi (a
server game defaults to 0.5) or another scoring rule gets a biased value; whether the JVM engine
(story 5) refuses such a game or warns is its decision.

## Storage

Generation `g` of size `s` is `<store>/<s>/<g>/model.onnx`: a local directory (`models/`,
git-ignored), whose promoted part is mirrored to an S3 bucket with the same keys (see The model
bucket below). Generation 0 is written
by `uv run export-generation --size 5 --generation 0 --out ../models` in `training/`
(`docs/development.md`), which does not overwrite an existing generation; `--seed` (default 0)
makes it reproducible. Every training size (`TRAINING_SIZES`: 5, 7, 9, 11 and 13) starts from
these defaults, with no shape, komi or seed of its own: 6 blocks of 64 channels, komi 4.5, seed
0. The training dashboard's "create generation 0" writes and publishes it for a size that has
none in the bucket.

Next to `model.onnx`, `model.pt` is the PyTorch checkpoint that training goes on from: a dict
with `config` (`size`, `blocks`, `channels` and, since 0.8.4, `policy_head`: `flat`, as before, or
`convolutional`; the ONNX model's inputs and outputs are the same) and `state_dict`, the weights and batch-norm
statistics. `<store>/<s>/<g>/` holds only promoted generations. `uv run train-generation --size
5 --generation g` writes a candidate for generation `g` to `<store>/<s>/candidates/<g>/`, with
`model.onnx` (its `generation` is `g`, its `komi` the candidate's), `model.pt` and
`training.json`, the metrics of the run:

| Key | Value |
|---|---|
| `size`, `generation`, `parent` | the board size, `g` and `g - 1` |
| `old_komi`, `new_komi` | the komi of the parent and the candidate's: the refitted komi, moved at most `komi_step` points from the parent's |
| `refitted_komi`, `komi_step` | the komi refitted from the parent's records, and the most the komi may move |
| `record_generations` | the generations whose self-play records were used |
| `records`, `validation_records` | how many records, and how many of them were held out of training |
| `samples`, `validation_samples` | the samples (one per move) of the training records and of the held-out ones |
| `epochs`, `sample_share`, `patience`, `best_epoch` | the most epochs, the share of the training samples each trains on, the epochs without a lower held-out total loss after which training stops (0: never), and the epoch whose weights are kept: the lowest held-out total loss, the last without held-out records; `losses` has one entry per epoch trained |
| `batch_size`, `policy_head`, `learning_rate`, `value_weight`, `weight_decay`, `seed`, `device` | the training settings; `policy_head` is missing before 0.8.4 (`flat`), `value_weight`, which the total losses count the value loss with, before 0.8.9 (1) |
| `uniform_policy`, `value_baseline` | the losses on the held-out samples of a network that knows nothing: a policy that finds every empty point and the pass equally likely, and the best constant value; null without held-out records, missing before 0.8.3. The policy gain and the value gain are these less the kept epoch's `validation_policy` and `validation_value` |
| `losses` | per epoch: `{"epoch", "policy", "value", "total"}`, means over the samples trained on, and `validation_policy`, `validation_value`, `validation_total` over the held-out samples (null without) |
| `duration_seconds` | the wall-clock time of the run |

A candidate becomes generation `g` only by winning its promotion match against `g - 1`
(`go3d.engine.Match`, `docs/development.md`): then `candidates/<g>/` is renamed to `<g>/`.
A candidate that loses is renamed to `<store>/<s>/rejected/<g>-<attempt>/`, the attempt
counting from 1, and the next candidate for `g` is trained into `candidates/<g>/` again. Each
rename is a single directory rename, and a promoted generation is never overwritten.

Every match, promoted or not, appends one line to the match log `<store>/<s>/matches.jsonl`, a
JSON object; lines are never rewritten:

| Key | Value |
|---|---|
| `size`, `generation`, `opponent` | the board size, the candidate's generation `g` and `g - 1` |
| `attempt` | the attempt of the candidate for `g`, from 1 |
| `games`, `planned_games` | the games that finished, and those the match was started with: it stops once it is decided. `planned_games` is missing before 0.8.6, when the two were the same |
| `simulations`, `seed` | the match settings |
| `threshold` | the candidate is promoted with more wins than this |
| `komi` | the komi the games were played at: that of `--komi`, else the candidate's |
| `margins_as_black`, `margins_as_white` | Black's score minus White's, without the komi, of each finished game that the candidate played as Black and as White; the promotion loop fits the komi of the next match to them. Missing before 0.8.8, and without the games that an older version played of a match |
| `candidate_wins` | the candidate's wins |
| `candidate_wins_as_black`, `candidate_wins_as_white` | its wins by colour, each of half the games, or about half in a match that stopped early |
| `promoted` | `true` if the candidate was promoted |
| `moved_to` | the candidate's new directory in the store, e.g. `5/1` or `5/rejected/1-2` |
| `duration_seconds`, `finished` | the match's wall-clock time (of a resumed match, its last run's only), and its end (ISO 8601, UTC) |

While it plays, the match appends one line per finished game to the candidate's progress file
`candidates/<g>/match-progress.jsonl`, a JSON object, so that `--resume` plays only the other
games after an interruption. The file moves with the candidate's directory, to `<g>/` or
`rejected/<g>-<attempt>/`, and is never published. A last line without its line end is
incomplete and ignored. The moves of a game that is being played are next to it in
`match-game-<number>.moves.jsonl` ([self-play-records.md](self-play-records.md), Unfinished games),
until its line is written.

| Key | Value |
|---|---|
| `game` | the game's number, from 0; the candidate is Black in the even ones |
| `candidate_is_black`, `candidate_won` | the candidate's colour and whether it won |
| `margin` | Black's score minus White's, without the komi; missing before 0.8.8 |
| `seed`, `games`, `simulations`, `komi` | the match settings, which a resumed match must have too; `komi` is missing before 0.8.8, when it was the candidate's |

### The test log

A test match (`go3d.engine.Versus`, or a server match started from the training dashboard,
`docs/development.md`) plays a promoted generation against `SetStrategy` bots or another promoted
generation. It never writes the match log, moves a candidate or promotes. When it has played
every game, it appends one line to the test log `<store>/<s>/tests.jsonl`, a JSON object; a match
that is stopped or fails appends nothing, and lines are never rewritten. A cloud test series
will write its log to the bucket as `<s>/tests/<run-id>.jsonl`, with the same lines.

| Key | Value |
|---|---|
| `size`, `player` | the board size and the generation that plays |
| `attempt` | only when a rejected candidate for the generation `player` plays, `rejected/<player>-<attempt>`, and not the generation itself |
| `opponent` | `{"generation": g}`, or `{"strategy": "a,b"}`: a bot that narrows the legal moves down with the strategies in their order and draws one of those left uniformly |
| `games`, `simulations`, `seed` | the match settings; `simulations` per move of a generation |
| `komi` | the komi the games were played at: the player's, under area scoring |
| `wins`, `wins_as_black`, `wins_as_white` | the player's wins, and by colour, each of `games / 2`; the player is Black in the even games |
| `played` | `engine` (by `Versus`, without a server) or `server` (by `BotClient`s on a `GoServer`) |
| `game_ids` | the server's ids of the games, in their order; empty for `engine` |
| `duration_seconds`, `finished` | the match's wall-clock time and its end (ISO 8601, UTC) |

### The model bucket

The S3 bucket `go3d-models-<account>-<region>` (`-staging` appended on the staging stack;
Terraform output `model_bucket_name`) holds the promoted part of the store under the keys of the
local one: `<s>/<g>/model.onnx`, `model.pt` and `training.json` (when there is one; generation 0
has none), and `<s>/matches.jsonl`. Nothing under `candidates/` or `rejected/` is uploaded there,
and no self-play record: a cloud training host mirrors those, with the match log and a
generation not published yet, to `training/state/<s>/` only, to resume an
interrupted run (`docs/development.md`, Cloud training). `go3d.engine.PublishModels` uploads a
local store to it (`docs/development.md`). A generation is immutable there too: a key the
bucket has with the content of the local file (its MD5 against the object's ETag) is skipped,
and if any key of a generation has another content the publish uploads nothing and fails,
naming the key. The match log is replaced by the local one each time; the bucket is versioned,
and the replaced versions expire after 30 days. Nothing is ever deleted from the bucket by the
engine.

`BotClient` plays a generation from the bucket with `--model-store s3://<bucket>`: it downloads
`<s>/<g>/model.onnx` to a temporary file, loads it and deletes the file. Self-play, training and
the match read only the local store. Credentials and region come from the AWS SDK's default
chain (environment, profile, or the role of the host).

## Worked example

Size 5, Black at (1,1,1), White at (3,3,3), Black to move after 2 moves:

- plane 0 (Black, to move): 1 at `[0, 0, 0]`, 0 elsewhere;
- plane 1 (White, the opponent): 1 at `[2, 2, 2]`, 0 elsewhere;
- plane 2: all ones;
- plane 3: 2 / 125 = 0.016 everywhere;
- plane 4: all zeros (the previous move was a stone).

The action for (3,3,3) is (2 · 5 + 2) · 5 + 2 = 62, and a pass is action 125. A `value` of 0.3
here means the network expects Black to win.
