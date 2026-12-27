# Development reference

Commands and test-game recipes for go-3. Moved here from `CLAUDE.md`; the rules agents must
follow live in `AGENTS.md`, the structure of the code in [architecture.md](architecture.md).

## Project overview

This is a 3D Go (Weiqi/Baduk) game implementation where the traditional 2D board is extended into
three dimensions on a cubic lattice. The project consists of a server that manages game state and
multiple client types (ASCII, 3D graphical, bot) that connect to play games.

**Static analysis**: see [STATIC_ANALYSIS.md](../STATIC_ANALYSIS.md) for code quality findings from
WartRemover and Scalafix.

## Build system and commands

### Building
```bash
# Build the project (compiles and packages)
sbt universal:packageBin

# Compile only
sbt compile

# Clean build artifacts
sbt clean
```

In Claude Code on the web, the SessionStart hook `.claude/hooks/session-start.sh` installs an
`sbt` wrapper in `~/.local/bin` that resolves everything from Google's mirror of Maven Central
(the default sbt repository is not reachable there), and compiles once to warm the cache.

The `universal:packageBin` command creates `target/universal/go-3d-<VERSION>.zip` containing
executables in `bin/` and libraries in `lib/`.

### Testing
```bash
# Run all tests
sbt test

# Run a specific test class
sbt "testOnly go3d.TestGoban"

# Run with test coverage
sbt clean coverage test coverageReport
```

### Running components

#### Server
```bash
# From sbt
sbt "runMain go3d.server.GoServer --port 6030 --save-dir saves"
# listening on this machine only (default --host 0.0.0.0: every address)
sbt "runMain go3d.server.GoServer --host 127.0.0.1 --port 6030 --save-dir saves"

# Benchmark mode (runs random games for performance testing)
sbt "runMain go3d.server.GoServer --benchmark 5 --print-step-size 10"
```

#### Clients
```bash
# ASCII client (for playing)
sbt "runMain go3d.client.AsciiClient --server localhost --port 6030 --size 7 --color b"
sbt "runMain go3d.client.AsciiClient --server localhost --port 6030 --game-id XXXXX --color w"

# GDX client (3D visualization, watch-only)
sbt "runMain go3d.client.GDXClient --server localhost --port 6030 --game-id XXXXX"

# GDX client replaying a game (Space/Backspace step forward/back); prints the current move on
# one stdout line, e.g. "[10/245] black @ 3 2 3" followed by a carriage return
sbt "runMain go3d.client.GDXClient --server localhost --port 6030 --game-id XXXXX --replay"

# Bot client
sbt "runMain go3d.client.BotClient --server localhost --port 6030 --size 7 --color b --strategy prioritiseCapture,closestToCenter"

# Any client against a server by URL instead of --server/--port, e.g. the Lambda API over HTTPS;
# --poll-interval-ms keeps bots below the API Gateway throttling limit
sbt "runMain go3d.client.BotClient --url https://abc.execute-api.eu-central-1.amazonaws.com --game-id XXXXXX --color w --poll-interval-ms 500"
```

#### Engine benchmark

`go3d.EngineBenchmark` (test scope) times what self-play calls on the rules engine:
`possibleMoves`, `makeMove`, `score` and `isOver` on a mid-game and a late-game position, and a
random playout from the start, per move. The positions come from random games with a fixed seed,
and each measurement is warmed up for as long as it runs (2 s), so a run of sizes 5, 7 and 9 takes
about 2 minutes.

```bash
sbt "Test/runMain go3d.EngineBenchmark 5 7 9"
```

`TestRulesAgainstReference` is the differential test of the rules: it plays seeded random games
on sizes 3 and 5 through `Game` and through `ReferenceRules`, a plain implementation written from
the rules, and compares the board, the captures, the legal moves, the reason each other point is
illegal, the end of the game and the score after every move. A faster implementation of the rules
has to pass it unchanged.

#### Rules probe

The rules probe (`src/test/scala/go3d/probe/`, story
`_bmad-output/specs/spec-alphazero-engine/stories/3-rules-probe.md`) plays the 8 `SetStrategy`
strategies against each other and themselves on sizes 5, 7 and 9 at komi 0.5. It scores every
game with area scoring and with area scoring plus captures. It runs in process, with no server.

```bash
# Smoke run: two games per pairing on size 5 (128 games)
sbt "Test/runMain go3d.probe.RulesProbe --sizes 5 --games 2 --seed 1 --out results/rules-probe/smoke"

# Full run with a budget per size
sbt "Test/runMain go3d.probe.RulesProbe --games 5=200,7=100,9=20 --out results/rules-probe"
```

Options: `--sizes 5,7,9`, `--games N` or `--games 5=N,7=N,9=N` (games per pairing), `--seed N`
(default 1), `--parallelism N` (default: the number of processors), `--out DIR` (default
`results/rules-probe`, git-ignored), `--strategies a,b,c` (default: all 8). Options that are not
valid run nothing and exit with code 2.

A size is played in rounds of one game per pairing. `--time-limit 5h` (or `90s`, `30m`) stops a
size after the round in which its time is up, so `--games` becomes the most games per pairing:

```bash
sbt "Test/runMain go3d.probe.RulesProbe --sizes 7,9 --games 200 --time-limit 5h --out results/rules-probe/run-5"
```

Every pairing has the same number of games, and a size that stops after n rounds has exactly the
games of `--games n`. The report gives the games per pairing that were played. The CSV and the
sample records are written after every round, so a run that is stopped keeps the rounds it played.

`--report-from DIR[,DIR...]` plays nothing. It writes `report.md` to `--out` from the
`games-<size>.csv` files of earlier runs, taking each of the `--sizes` from the last listed folder
that has its CSV. This combines runs, for example size 5 of one run with sizes 7 and 9 of another:

```bash
sbt "Test/runMain go3d.probe.RulesProbe --report-from results/rules-probe/run-3,results/rules-probe/run-4 --out results/rules-probe/combined"
```

The CSV files do not record the seed, the parallelism or the time per size, so the rebuilt report
leaves them out.

The output directory gets:

- `games-<size>.csv`: one row per game. The same options and seed give the same rows, whatever
  the parallelism.
- `report.md`: the numbers used, the stop rule and the metrics for each size: Black win rates,
  ratings with a first-move term, fitted komi (from the median margin, unlike training's refit),
  game length, territory, captures and flip rate.
- `archive/`: about three sample games per pairing. `go-server --save-dir <out>` serves them to the
  viewer.

The stop rule fires when the flip rate, pooled over a size's pairings, is at least 10% at any size.
The flip rate is the share of games whose winner changes when the captures are added. The report
only says whether the rule fired: whether to keep area scoring or run the size-5 rules lab is the
user's decision.

### Training (Python)

`training/` is a separate [uv](https://docs.astral.sh/uv/) project (Python 3.12, PyTorch, ONNX)
for the AlphaZero engine; the Poetry project at the root is unrelated. It defines the board
encoding, the action indexing and the policy-and-value network of
[model-contract.md](model-contract.md), exports the untrained generation 0 to ONNX and trains
the next generations from the self-play records. The CI job `Training (Python)` runs its lint,
type check and tests.

```bash
cd training
uv sync                    # once: creates training/.venv, with the CUDA build of PyTorch on Linux
uv run pytest              # all tests
uv run ruff check          # lint (rules and line length 100 in pyproject.toml)
uv run ruff format --check # formatting; `uv run ruff format` fixes it
uv run mypy                # type check of go3d_training

# Untrained generation 0 for size 5: writes ../models/5/0/model.onnx and model.pt
# (models/ is git-ignored)
uv run export-generation --size 5 --generation 0 --out ../models
```

Self-play, training, the match and the promotion loop run on the training sizes 5, 7, 9, 11 and
13, with one network per size: the policy and value heads are dense over the s³ points, so no
weights carry across sizes. 5, 7 and 9 are trained; 11 and 13 can be started (generation 0 and a
launch) but are not trained in 0.8.0. Each size starts from its own generation 0 at komi 4.5
(`--size 7` or `--size 9` above), with the same 6 × 64 tower and 200 simulations per move on
every size. `SelfPlay`, `Match`, `Versus`, `PublishModels`, `train-generation`, `promotion-loop`
and `flip-rate` refuse any other size with code 2, naming the list; `export-generation` takes any
odd size from 3 to 25. The list is `TRAINING_SIZES` in `training/go3d_training/common.py`; the
engine's `Cli.Sizes` and the Terraform variable `training_sizes` (the host role's model prefixes
and the status page's cards) are copies of it, which `training/tests/test_training_sizes.py`
pins to it, and the dashboard takes it from `/api/defaults`.

Options: `--seed N` (default 0, the same seed gives the same network), `--blocks N` (default 6),
`--channels N` (default 64). An even size, a size below 3 or above 25, a blocks or channels count
below 1, a generation other than 0 (`train-generation` makes the others) or an existing
`<out>/<size>/0/` writes nothing and exits with code 2: with another seed or shape, generation 0
would no longer be the network that played its records.

Without a GPU, or to keep the download small, take the CPU build of PyTorch as CI does. `uv run`
syncs the environment back to the default build unless it is given the same extra:

```bash
uv sync --extra cpu
uv run --extra cpu pytest  # or uv run --no-sync pytest
```

A candidate for generation `g` is trained from the checkpoint of the promoted generation `g - 1`
on the self-play records of generations `g - window` to `g - 1`
([self-play-records.md](self-play-records.md)):

```bash
# after: sbt "engine/runMain go3d.engine.SelfPlay --size 5 --generation 0 --games 200"
cd training
uv run train-generation --size 5 --generation 1   # writes ../models/5/candidates/1/
```

Options: `--models DIR` (default `../models`), `--records DIR` (default `../selfplay`),
`--window N` (default 2), `--epochs N` (default 2 on size 9, else 10), `--batch-size N` (default 256),
`--value-weight X` (of the value loss; default 0.1 on size 9, else 1),
`--learning-rate X` (AdamW with weight decay 1e-4; default 0.0001 on size 9, else 0.001),
`--policy-head flat|convolutional` (default convolutional on size 9, else the parent's; see The
recipe of a size below), `--seed N` (default 0) and
`--device cuda|cpu` (default cuda, the CPU when CUDA is not available). Each move of a record is
a sample, trained under a random one of the cube's 48 symmetries; the loss is the policy
cross-entropy against the search's visit shares plus the value's mean squared error. Half the
samples of each epoch, drawn at random, have their colours exchanged: the plane that names the
colour is inverted, and the value is the result as if the komi counted for the other player. Before
0.8.9 each colour learned only from its own moves, which made the network two players, and the lead
of one grew with each generation. Playing without search at komi -0.5 on size 9, White led by a
median of 5.5 points in generation 12 and 30 in 13. A 13 trained from the same 300 games led by 12.5
and 28.5 (two seeds) before the change and by -2.5 and -8 after it; and any of these networks is
even once it plays both sides as the same colour. Each epoch
trains on a random `--sample-share` of the samples (default 0.75 on size 9, else 0.125).
`--validation-share` (default
0.05, at least one record and never all) holds records out of training; after each epoch their
losses are measured, and the candidate keeps the weights of the epoch with the lowest held-out
total; training stops after `--patience` epochs (default 2; 0 trains all `--epochs`) without a lower
one. Every position of a game shares its result: trained on all of them for 10 epochs, the
size-9 candidates of 0.7.86 had a value loss of 0.10 to 0.15 on their own games and 1.4 to 1.7 on
games they had not seen, worse than always predicting 0 (1.0), and lost their matches. The same seed
and records give the same weights on the CPU. The candidate's komi is refitted from the
records of `g - 1`: the half-integer, within ±(size³ - 0.5), at which Black wins the share of
those games nearest 50% (Black wins when its area margin over White is above the komi); among
komis equally near 50%, the one nearest the median margin, and the higher one if still tied. The
median margin alone gave 5.5 on size 7, where Black won 36% of the games and the value head
learned the colour; the share gives 4.5 there, at 51.5%. The refitted komi moves at most
`--komi-step` points (default 1; 0 keeps the parent's) from the parent's: on size 9 it swung 4.5,
5.5, 0.5, 2.5, and each swing relabels the games near it, which pile up just above 0 since every
game runs to the move limit, where Black has made one move more. Every value target is the result at
that komi, which the candidate's metadata carries, not at the komi the game was played at. The
losses of each epoch are printed and kept in `training.json` (see
[model-contract.md](model-contract.md)).

A missing checkpoint of `g - 1` (a generation 0 exported before 0.7.56 has none: re-export it with
the same `--seed`, `--blocks` and `--channels` to another `--out` and copy its `model.pt` next to
the `model.onnx`), a checkpoint that is not the network of the
`model.onnx` next to it (board size, blocks, channels or generation), no records in the window or
none of `g - 1`, a record that is not valid, or an existing candidate or promoted generation `g`
writes nothing and exits with code 2. The candidate only becomes generation `g` in
`models/<size>/g/` once it beats `g - 1` in a promotion match (see Promotion below).

#### The recipe of a size

The flat policy head has weights of its own for every pair of a point and an action; the
convolutional one makes each point's logit from that point's features, with the same weights
everywhere, so what it learns at one point holds for all. A candidate whose recipe has another kind
of head than its parent starts from the parent's weights and a new head. `RECIPES` in `common.py`
holds the sizes with settings of their own, which is size 9: with the usual recipe its policy was
still uniform after 9 generations, and candidate 10 was rejected 8 times.

`bakeoff.py` compares recipes on the records of a generation. It trains each of its `VARIANTS` from
that generation with two seeds, measures all of them on the same 160 games, which no training has
seen, and gives the gain over a network that knows nothing with a bootstrap interval over the games:

```bash
cd training
uv run python -m go3d_training.bakeoff --size 9 --parent 9 --cache <dir> --out <dir>/results.json
```

On the 1696 games of generation 9 (8 GB laptop GPU, 15 to 25 minutes per variant and seed; the
cache keeps the samples on disk), measured before size 9 had its own recipe, the last row, which is
its variant `default` now:

| Recipe | Policy gain | Value gain |
|---|---|---|
| learning rate 1e-3, flat head | -0.002 [-0.006, 0.003] | 0.010 [-0.036, 0.054] |
| learning rate 1e-4, flat head | 0.076 [0.072, 0.080] | 0.018 [-0.025, 0.062] |
| learning rate 1e-3, convolutional head | 0.093 [0.089, 0.096] | 0.010 [-0.036, 0.055] |
| learning rate 1e-4, convolutional head | 0.088 [0.084, 0.091] | 0.027 [-0.017, 0.070] |

A weight of 0.25 for the value loss and a third head that predicts each point's owner gained nothing
worth having and are not in the code. The network of the last row (seed 1) won 93 of 100 games
against generation 9 at 200 simulations. The match was played with that recipe only, so it does not
say how much either part of it adds, and no recipe has a value gain that is clearly above 0.

Since 0.8.9 size 9 trains 2 epochs on 75% of the positions each, with a weight of 0.1 for the value
loss. Before, up to 10 epochs on 12.5% each stopped at the lowest held-out total, which the value
loss dominates: after 2 to 4 of them, half a pass over the positions at most. A 13 was trained on 300
games of generations 11 and 12 and played generation 12 at 200 simulations and komi 0.5:

| Training | Wins as Black | Wins as White | Colour (points) | Strength (points) |
|---|---|---|---|---|
| 0.8.8 | 11 of 50 | 39 of 50 | -15.4 [-24.3, -8.9] | -4.8 [-13.6, 1.7] |
| colours exchanged | 9 of 37 | 15 of 37 | -5.8 [-10.7, -0.7] | -6.6 [-11.7, -1.4] |
| colours exchanged, this recipe | 25 of 50 | 29 of 50 | 0.9 [-4.0, 6.0] | 2.9 [-2.0, 7.8] |

Colour is half the sum of the mean margins, Black minus White, of the candidate's games as Black and
as White, strength half their difference. Each row is one training run.

### Engine

The sbt subproject `engine` (`engine/src/main/scala/go3d/engine/`) plays a model generation: it
loads `<store>/<size>/<generation>/model.onnx` with ONNX Runtime, refuses a model
whose contract (`contract_version`, `board_size`, `input_planes`, `actions`, `scoring_rule`) does
not fit the engine and the game, and chooses each move with a PUCT tree search on `Game`. A game
whose komi differs from the model's is played with a warning. The root project aggregates
`engine` for `compile`, `test` and the format check, but never depends on it: `sbt assembly` (the
Lambda jar) and `Universal / packageBin` are built from root alone, without ONNX Runtime.

The search (in self-play, matches and `BotClient`) offers a pass only in reply to the opponent's
pass, or when every legal stone move fills one of its own single-point eyes (an empty point whose
neighbours are all its own stones), which includes having no legal stone move. The rule holds at
every node of the tree, so the search never models an early pass by either side. Without it, an
early pass looked safe, since a two-pass end below the komi margin is a White win: on size 7 the
candidates passed away their lead as White, and self-play taught that pass to the policy. Games
are fill-ups that end on a settled board or at size³ moves, so self-play gets slower. `Game`, the
server and the Lambda still accept a pass from any player at any time.

`BotClient` plays a model with `--strategy model:<generation>` when it runs from the engine's
classpath; run from root, that strategy fails with a message. The model is chosen by the size of
the game:

```bash
# Generation 0 of size 5 (see Training above), against a heuristic bot
cd training; uv run export-generation --size 5 --generation 0 --out ../models; cd ..
sbt "engine/runMain go3d.client.BotClient --server localhost --port 6030 --size 5 --color b --strategy model:0 --simulations 100"
sbt "runMain go3d.client.BotClient --server localhost --port 6030 --game-id XXXXX --color w --strategy closestToCenter"
```

Options: `--model-store DIR` (default `models`, relative to the directory sbt runs in; or
`s3://<bucket>` for the model bucket, see Publishing below) and `--simulations N` (default 800 per move; a size-5 game then takes several minutes, 100 is
enough to check that a model plays). Without `--seed` a model plays its most visited moves, so
two model bots repeat their game; with `--seed N` it samples its first size³ / 8 moves from the
root visits with a generator of seed N, as a generation does in a match, and a heuristic bot
draws its moves from that seed too. `--max-thinking-time-ms` and `--parallel` apply to the
heuristics only and are ignored for `model:`. A missing model, a model for another size or
another contract, and a strategy that combines `model:` with heuristics play nothing and exit
with code 1; a generation missing from the bucket names its key, e.g. `s3://<bucket>/5/7/model.onnx`. The engine tests use a fake evaluator for the search and a small committed
fixture, `engine/src/test/resources/models/5/0/model.onnx` (`export-generation --size 5
--generation 0 --blocks 1 --channels 4`); `TestOnnxModel` pins its outputs as computed in
Python.

ONNX Runtime is the GPU build (`onnxruntime_gpu`, CUDA 13 and cuDNN 9), which has the CPU
provider too: `BotClient` and the tests run on the CPU, self-play on CUDA when it can. The GPU
jar is about 400 MB and has native libraries for linux-x64 and win-x64 only: unlike the CPU jar,
not for macOS or linux-aarch64, so the engine does not run there.

#### Self-play

`SelfPlay` plays a generation against itself and writes one record per game for training, in
the format of [self-play-records.md](self-play-records.md):

```bash
sbt "engine/runMain go3d.engine.SelfPlay --size 5 --generation 0 --games 4 --simulations 50"
```

The records go to `selfplay/5/0/<game id>.json` (`selfplay/` is git-ignored). Each game starts
at the komi of the model. The search adds Dirichlet noise to the root priors (α = 10 / the
number of actions it offers, ε = 0.25); the first size³ / 8 moves (15 on size 5) are drawn in
proportion to the root visits, the later ones are the most visited. At the end it prints the
games and moves played, the games per hour, the positions per network call on average, the share
of the slots' time that was idle and how long the games ran after the last one started (a game
starts as soon as a slot is free, so only that tail leaves slots empty), the time
per simulation in the network (`Evaluator.evaluate`, waiting for the batch included) and in the
engine (the rest of the search and the rules), and Black's win rate. The times are summed over
the games played at the same time, so with `--parallel` they are thread time, not wall time.

The games played at the same time share one `BatchingEvaluator` per model: a thread of its own
sends the positions their searches wait for to the network together, as one `[n, 5, s, s, s]`
tensor, at most `--parallel` of them. Each search still waits for its one leaf (no virtual
loss), so a game plays the same moves at any batch size when the network gives the same
evaluations. ONNX Runtime may round a batch differently in the last bits of a float, so a run
is reproducible only with an explicit `--parallel 1` (on the CPU). `BotClient` plays one game and
does not batch. A game that waits longer than 10 minutes for its batch
(`BatchingEvaluator.EvaluationTimeout`) fails with "no evaluation within 10 minutes" and the run
exits 1, so a network call that never returns does not hang an unattended run.

A batch is what waits when the network finishes the last one, plus what arrives within 200 µs
of its first position (`BatchingEvaluator.LingerNanos`); with `--parallel 1` the game's own thread
calls the network, as before batching. Size-5 generation 0 (6 × 64), 200 simulations, CUDA on the
RTX A1000, the JVM pinned to ten logical CPUs (`taskset -c 0-9`), the same seed and games before
batching (0.7.62) and after (0.7.63):

| `--parallel` | games | before | after | positions per call |
|---|---|---|---|---|
| 1 | 8 | 95 s, 302 games/h | 98 s, 294 games/h | 1.0 |
| 8 | 8 | 159 s, 181 games/h | 51 s, 564 games/h | 5.9 |
| 16 | 16 | 332 s, 174 games/h | 76 s, 754 games/h | 11.0 |
| 32 | 32 | 602 s, 191 games/h | 139 s, 827 games/h | 19.3 |

Before, concurrent one-position calls queued on the GPU, so `--parallel` slowed self-play down.
After, `--parallel 32` uses about 1.4 cores and 150 MB of GPU memory, so it is the default; 64
games at a time were not faster (618 games/h, on games of another seed), and waiting 1 ms for a
batch was slower. Runs on the shared machine vary by about 15%: four runs at `--parallel 32` gave
782 to 893 games/h. The default was measured on CUDA self-play only; it applies, unmeasured, to
`Match` and to runs on the CPU.

On the GPU a batch is filled up with empty boards to 1, 2, 3, 4, 6, 8, 12, 16, 24, 32, ... positions
(`OnnxModel.gpuBatch`), whose evaluations are dropped. ONNX Runtime's CUDA convolutions are slow
when the batch size keeps changing among many (one call, RTX 4060, every size run before):

| batch sizes | size 5 | size 7 |
|---|---|---|
| always 32 | 1.9 ms | 3.8 ms |
| any of 10 to 32 | 8.0 ms | 8.1 to 10.6 ms |
| those, filled up to 12, 16, 20, 24, 28 or 32 | 1.4 ms | 3.1 ms |

The session options for the memory pattern, the convolution workspace and the arena made no
difference. With it, 32 games of size 7 (40 simulations, `--parallel 32`, four CPU cores) took
86 s instead of 163 s, at a GPU load of 70% instead of 33%. The table above and the g4dn.xlarge
logs up to 0.7.102 are from before. On those hosts the search took 0.3 to 0.7 of a core, so more
CPU cores would not have helped.

Options: `--simulations N` (default 200 per move), `--seed N` (default 1), `--parallel N` games at
the same time sharing the model's batches (default 32, the best measured above), `--model-store DIR`
(default `models`), `--out DIR` (default `selfplay`), `--device cuda|cpu` (default `cuda`) and
`--resume`. Without a usable CUDA provider (no GPU, CUDA or cuDNN) `cuda` logs a warning and runs on
the CPU; the report names the device used. ONNX Runtime loads its native libraries once per JVM, so
run one `SelfPlay` per sbt invocation: a second `runMain` in the same sbt session cannot load the
CUDA provider again and falls back to the CPU. The same seed and options give the same records with
`--parallel 1` on the CPU, which must be given, since the default is 32. Options that are not valid
(`--games 0`, a size not in the training sizes, no `--generation`) write nothing and exit with code
2, a missing model with code 1. A run whose records exist already exits with code 1 before it plays,
unless `--resume` is given: then it plays only the games of the run that have no record yet. Each
record is written to a temporary file and renamed, so an interrupted run leaves no partial record.
The moves of a game that is being played are in a file of their own
([self-play-records.md](self-play-records.md), Unfinished games), from which `--resume` goes on in
the middle of the game: an interruption costs the move being searched, not the game. A game that
went on this way draws other random numbers from there than in an uninterrupted run. Without
`--resume`, the file of an unfinished game stops the run as a record does.

#### Promotion

`Match` plays the candidate for generation `g` (`models/<size>/candidates/g/`) against the promoted
generation `g - 1`, and promotes it if it wins more than the threshold:

```bash
sbt "engine/runMain go3d.engine.Match --size 5 --generation 1"
```

Each side is Black in half the games. Every game starts at the komi `--komi`, or without it at the
candidate's (the refitted one of its metadata). Each side searches with its own network, with
`--simulations` per move and no root noise; the first size³ / 8 moves are drawn in proportion to
the root visits, so the games differ, the later ones are the most visited. The result goes as one line to the match log
`models/<size>/matches.jsonl` ([model-contract.md](model-contract.md), Storage), promoted or
not. Then the candidate's directory is renamed: to `models/<size>/g/` if it won, else to
`models/<size>/rejected/g-<attempt>/`, the attempt counting from 1, which frees `candidates/g/` for
the next try. The report gives the candidate's wins as Black and as White.

The promotion loop sets `--komi` so that both colours win about equally often: midway between the
median margins of the candidate's games as Black and as White in the newest match that has at least
15 of each (`go3d_training/match_komi.py`). The candidate's komi is refitted from self-play, whose searches have root noise, and does not fit games
without it: on size 9 at komi -0.5 White won 48% of 496 self-play games of generation 14, but 88% of
200 games of a match. Colour then decides most games, and a stronger candidate stays near 50%.
Matches with root noise would be even too, but hide strength: over 16 games each, generation 14
beat generation 12 by 13.6 points without noise (95%: 7.9 to 19.2) and by -0.2 with it (-4.3 to
4.0). Until the match log has such a match, one is played at `promotion-loop --first-match-komi K`
(in the dashboard, under the other options), or without it at the candidate's komi. An interrupted
match goes on at the komi it began with. Rejections at an unfair komi still count towards a stall
and `--max-rejections`.

The match stops once it is decided: when the candidate has won more than 60% of the match's games,
or lost at least half of them. Of 200 games that is 121 wins or 100 losses. If the games left could
still change the result, as with a `--threshold` above 60%, it goes on until they cannot. The games
being played at that moment are given up; the match log and the report count the games that
finished. Which games those are depends on `--parallel` and the timing, but the decision is that
of the whole match.

Each game that finishes goes as one line to `candidates/g/match-progress.jsonl`
([model-contract.md](model-contract.md), Storage), which moves with the candidate's directory.
`--resume` finishes an interrupted match: it plays only the games that the file does not record
(a game's seed comes from the match's seed and its number, so with `--parallel 1` on the CPU it
is the same game whichever run plays it), then decides, logs and renames as a fresh match does,
on all the games. The report gives the games played in this run and those recorded before, and
the match log's `duration_seconds` is the time of this run only. A last line without its line end
is cut off and its game played again; lines of a match with another seed, games, simulations or
komi fail before anything is played. Without `--resume` an existing progress file fails the match in
the same way, as an existing record fails self-play. The moves of the games being played are saved
next to it, in `match-game-<number>.moves.jsonl`, and `--resume` goes on from them as in self-play.

Options: `--games N` (default 100, an even number), `--threshold N` (default 55: promoted with
56 wins or more), `--komi K` (default: the candidate's; a half-integer such as -3.5),
`--simulations N` (default 200), `--seed N` (default 1; the same seed and models give the same
games with `--parallel 1` on the CPU), `--parallel N` (default 32; each model has a batching evaluator of its own), `--model-store DIR` and `--device cuda|cpu` as for
self-play. The report also gives the games per hour and the positions per network call of each
model. Options that are not valid exit with code 2. A promoted generation
`g`, a missing candidate or generation `g - 1`, a model that does not load, or a progress file
of another match or without `--resume` plays, logs and renames nothing and exits with code 1.

#### Test matches

`Versus` measures a promoted generation against `SetStrategy` bots or another promoted
generation, without promoting or moving anything:

```bash
sbt "engine/runMain go3d.engine.Versus --size 5 --generation 2 --opponent closestToCenter"
sbt "engine/runMain go3d.engine.Versus --size 5 --generation 2 --opponent 0 --games 20"
```

`--opponent` is a generation's number, or strategies with commas in between, which the bot
applies in their order to the legal moves before it draws one of those left uniformly from the
game's seed, as `BotClient` does; it passes only when no legal move is left. Each side is Black in
half the games, every game starts at the player's komi with area scoring, and a generation plays
as in a promotion match (sampled opening, then the most visited moves). The result goes as one
line to the test log `models/<size>/tests.jsonl` ([model-contract.md](model-contract.md), The
test log) once every game is played; an interrupted or failed run logs nothing, and the match log
is never written. With `--attempt A` the rejected candidate `rejected/<g>-<A>` plays in place of
generation `g`. The report ends with `player won W of N games: ...`. Options: `--games N`
(default 10, even), `--simulations N` (default 200, per move of a generation), `--seed N` (default
1), `--parallel N` (default 32), `--model-store DIR` and `--device cuda|cpu`. Options that are not
valid, the same generation twice among them, exit with code 2; a generation that is not in the
store, an unknown strategy or a failed game exits with code 1.

The training dashboard starts test matches from its page (below), on the engine with `Versus` or
on a server, whose games can be replayed.

`promotion-loop` chains self-play, training and the match until it has promoted `N`
candidates. Run it in `training/`; the JVM steps run as `sbt "engine/runMain ..."` in the
repository root, one JVM each, since ONNX Runtime loads CUDA once per JVM, or with `--engine
<launcher>` through the engine's launcher, which `sbt engine/stage` builds once
(`engine/target/universal/stage/bin/go-3d-engine`), with `java` and its
`--enable-native-access=ALL-UNNAMED`, without sbt:

```bash
cd training
uv run promotion-loop --size 5 --promotions 1
```

With `p` the latest promoted generation, `g = p + 1` and `attempt` one more than the highest
rejected attempt of `g` (1 if none), it works out the next step from the store and the records:
the match if `candidates/g/` exists (with `--resume`, which plays only the games an interrupted
match left); else a self-play batch of `p` if `selfplay/<size>/p/` has fewer than `attempt`
batches of records (batch `k` has seed `k` and `--resume`); else training of `g`. After a
rejection, `p` thus plays another batch, which adds to its records, and `g` is retrained on the
larger set; the match's seed is the attempt. A rerun after an interruption therefore goes on
with the step that was interrupted; only an interrupted training starts over. It stops after
`--promotions N` promotions; once the candidates have stalled (below); once a match rejects the
candidate for the `--max-rejections K`th
time (default 5), counting its rejections in earlier runs too (attempt `k` rejected is the `k`th;
a run started past the limit plays one attempt), it gives up with exit code 1 and the line
`promotion-loop: exceeded rejections: …`, naming
the candidate and the last match, which the dashboard shows as the outcome "exceeded
rejections" (the error line of a loop before 0.7.116 too); it stops with an error at the first
step that fails.

The candidates for a generation have **stalled** (`stall.py`) once more games with the same recipe
are not expected to promote one other than by luck: at least 3 were rejected, and the one-sided 95%
upper bound of the share of games that they won together is below the threshold, which with three
matches of 100 games is 150 wins or fewer. Only candidates trained with the recipe in use count (the
learning rate and the policy head of their `training.json`), so a new recipe starts afresh. On the
matches of sizes 5, 7 and 9 up to 0.8.4 the rule holds for 6 of the generations, always at the third
rejection; in 5 of them a later attempt was promoted, after about 3 more. The best of the rejected
candidates then plays its grandparent, generation `g - 2`, in a test match of 100 games
(`Versus --attempt`), and the loop gives up with exit code 1 and the line
`promotion-loop: stalled: …`, the outcome "stalled" of the dashboard, which names the causes that
the numbers point to:

| Cause | Shown by |
|---|---|
| the policy learns next to nothing | a policy gain under 0.05, the mean of the rejected candidates |
| the value does not hold for games it has not seen | a value gain under 0.05, likewise |
| self-play repeats itself | under half of the first 6 moves distinct in the parent's newest 100 games |
| strength goes in a circle or is forgotten | the upper bound of the wins against the grandparent is under half |

A number that was not measured names no cause. The loop changes nothing by itself: compare recipes
with `bakeoff.py` and set the better one in `RECIPES`. A run started after a stall plays one more
attempt, which may still be promoted.

Options: `--selfplay-games N` (default 200 per batch: keep it the same across runs, the batches
are counted by it), `--match-games N` (default 100), `--threshold N` (default 55; from
the second attempt on, a match has twice the games and the threshold: an equal player wins more than
55 of 100 games in 14% of the matches, more than 110 of 200 in 7%),
`--simulations N` (default 200, for self-play and the match), `--parallel N` (games at the same
time in the JVM, default 32; 1 to reproduce a run on the CPU), `--device cuda|cpu` (default
cuda), `--models DIR` (default `../models`), `--records DIR` (default `../selfplay`),
`--repository DIR` (where sbt runs, default `..`), `--sbt CMD` (default `sbt`), `--engine
LAUNCHER` (default none: sbt), `--bucket B` (publish to the model bucket `B` after each
promotion, see Publishing, and pull and push the size's state there, below; default none),
`--aws CMD` (the AWS CLI of that state, default `aws`), `--host-syncs-state` (a cloud host's
bootstrap passes it: the host pulls and pushes the state itself, and the loop with `--bucket` only
publishes) and `--log FILE` (the run log, below). `--engine` is taken as an absolute path, since
the steps run in `--repository`. The
paths are passed to sbt as absolute paths and may not contain spaces.

With `--bucket`, a loop on this machine keeps the size's state in the bucket as a cloud host does
(Cloud training, below; `go3d_training/state.py`), so that a local run goes on from a cloud run
of its size and the other way round. Before its first step it fetches the published match log
`<size>/matches.jsonl` and the state's, and stops with code 1, writing nothing to the store, if
the local one, the published one and the state's do not all start the longest; then it syncs the
published generations into `models/<size>/`, the state's records and store over the local ones,
keeps the longest match log and logs `state: N self-play records, M interrupted matches`. A sync
of the pull that fails stops the loop with code 1 too, after what the syncs before it wrote (the
match log is written last), and no push follows; a rerun pulls again. After every step and at
its end, however it ends, it pushes the store's unpublished part (generations not published when
it pulled, candidates, rejected candidates, the match log) and the records to
`training/state/<size>/` with `aws s3 sync --delete`, hidden files left out, each sync limited to
60 s as on a host; a push that fails or times out is logged and the loop goes on, and the next
one catches up. The AWS CLI uses the credentials and region of its environment
(`AWS_PROFILE`, `AWS_REGION`), which the training dashboard sets for the loops it starts.

The loop writes its lines and the output of its steps to stdout and to the run log, by default
`../runs/<start time>-<size>-local.log` (`runs/` at the repository root, git-ignored), where the
training dashboard finds the runs of this machine, those started from a shell included. Each line
starts with its time, `2026-12-18T17:00:00Z ` (UTC); the dashboard reads logs with and without
it. Its first line names the loop's process, `promotion-loop: pid <pid> started at <time>:
<arguments>`;
its last says how it ended: `<N> promoted, generation <g> is the latest`, `error: ...`, or
`stopped by TERM: the next run goes on from here`. TERM, to the loop or to its process group,
stops the step (KILL after 20 s if it does not end; a further TERM is ignored), writes that
line and exits with code 143; Ctrl-C does the same with `stopped by Ctrl-C: ...` and code 130.
The next run goes on from the step, as after any interruption. On a cloud host the bootstrap
passes its own log as `--log`, which is the loop's stdout already, so each line is written once.

One iteration on sizes 7 and 9, measured with 0.7.65 on the RTX A1000, cores 0–9, 200
simulations and `--parallel 32` (`BotClient`: 800 simulations on the CPU, per model move). Every
game ran to the size³ move limit without a pass; the spread on size 7 is the shared machine:

| Size | self-play, 200 games | training | match, 100 games | `BotClient` move |
|---|---|---|---|---|
| 7 | 2 h 37 min to 3 h 19 min | 31 min (200 games), 63 min (400) | 38 to 89 min | 3.8 s |
| 9 | 12 h 19 min | 2 h 27 min (200 games) | 2 h 15 min | 6.2 s |

Size 7 promoted at the second attempt: the candidate trained on 200 games won 55 of 100, one
short, the one on 400 won 70. Size 9 promoted at the first, with 60.

`flip-rate` checks the scoring rule on self-play games: it counts the records of the given
directories, pooled, whose winner changes when the stones each side captured are added to its
area, the flip definition of the rules probe. It prints the games, the flips and the flip rate
twice: at the probe's komi 0.5, with whether the rate reaches the probe's 10% stop rule, and at
each game's own komi, for information only:

```bash
cd training
uv run flip-rate --size 9 ../selfplay/9/0
```

A directory without records, or a record that is not valid (another size, or a record version
other than 1 or 2, among them), counts nothing and exits with code 2, naming it. Whether a fired
rule leads to the rules lab is the user's decision. On the 200 size-9 games of generation 0 the
rate is 4.0% at komi 0.5 (8 flips), below the stop rule.

#### Publishing

`PublishModels` publishes the promoted generations of one size and its match log from a local
store to the model bucket ([model-contract.md](model-contract.md), The model bucket), whose name
is the Terraform output `model_bucket_name` (`infra/terraform/go3d-readonly`):

```bash
sbt "engine/runMain go3d.engine.PublishModels --size 5 --bucket go3d-models-<account>-eu-central-1"
sbt "engine/runMain go3d.client.BotClient --server localhost --port 6030 --size 5 --color b --strategy model:1 --model-store s3://go3d-models-<account>-eu-central-1"
```

Options: `--model-store DIR` (default `models`). It prints a line per key, uploaded or skipped
because the bucket has it with the same content already, so a second run uploads no generation
file and only replaces `matches.jsonl`. A generation key whose content in the bucket differs
from the local file uploads nothing and exits with code 1, naming the key; options that are not
valid exit with code 2. Credentials and region come from the AWS SDK's default chain: locally an
admin profile (`AWS_PROFILE`, `AWS_REGION=eu-central-1`), on a cloud host its role, which needs
`s3:ListBucket` besides `s3:GetObject` and `s3:PutObject`: without it S3 answers the check of a
key that is not there yet with 403 instead of 404, and the publish fails. Candidates,
rejected candidates and self-play records stay local, and nothing reads models from the bucket
but `BotClient`.

`promotion-loop --bucket <bucket>` runs `PublishModels` for its size after each promotion, as a
step of its own (`publish of generation g to s3://<bucket>`); a failed publish stops the loop
like any other step, with the promotion kept, and `PublishModels` by hand then catches up.
Without `--bucket` the loop publishes nothing.

#### Cloud training

`cloud-run` runs one `promotion-loop` on a cloud GPU spot host, under the cost limits of the
Terraform stack (`infra/terraform/go3d-readonly/training.tf`). It runs locally in `training/`,
calls the AWS CLI with the operator's profile (no boto3, no static keys; why AWS spot and which
GPUs: `docs/host-evaluation.md`) and needs the stack applied and the size's promoted generations,
generation 0 at least, published to the model bucket (it checks for `<size>/0/model.onnx` there;
the training dashboard's "create generation 0" exports and publishes it for a size that has none).
Every launch needs the user's approval, given for that run:

```bash
cd training
uv run cloud-run --profile <profile> --commit "$(git rev-parse HEAD)" --hours 1 --dry-run \
  -- --size 5 --promotions 1 --selfplay-games 20 --match-games 10
uv run cloud-run --profile <profile> --commit <sha> --hours 9 -- --size 7 --promotions 1
```

The arguments after `--` go to `promotion-loop` unchanged and are checked as `promotion-loop`
checks them (`option_parser` and `invalid_options`) before anything is launched; the host adds
`--bucket <model bucket>`, so they may not contain it. The commit must be pushed to the
repository the host clones.

Before it launches, `cloud-run`

- lists the training hosts (tag `go3d-training-run`) that are not terminated in every enabled
  region, and stops there while one of them is of the run's size, or while a region cannot be
  listed: one host runs per size, the size read from the host's run id (a host whose run id has
  none holds up every size). Hosts of other sizes run alongside; two in one region can exceed
  its spot G quota, and then the launch fails on that offer and tries the next;
- then finds the usable offers in every enabled region: x86_64, an NVIDIA GPU with 6 GiB or more, 4
  vCPUs and 16 GiB or more, a G family that the Deep Learning Base OSS Nvidia Driver GPU AMI
  (Ubuntu 24.04) supports (`AMI_FAMILIES`), a region with a default VPC and a spot G quota
  (`L-3819A6DF`) of at least the type's vCPUs, and an availability zone with a default subnet.
  The region must also have the AMI. It prints the ten cheapest (`LAUNCH_OFFERS`), and how many
  regions an AWS error excluded, and tries them in order over all (region, zone, type). The
  cheapest is the one with the lowest cost per game, for every size: the price with the disk
  and the IP address, over the measured speed of the GPU (`SPEEDS`: the L4 plays 2.9 times as
  fast as the T4, and a GPU that was not measured counts as a T4). Until 0.7.118, sizes above 9
  went by the price per hour, since a reclaim lost their long games; the games in progress are
  saved since 0.7.112. An offer that the limits below refuse is left out.
  Offers of one price go by AWS's spot placement score of their zone (1 to 10), the best first,
  since spot reclaims follow capacity, not price: one `ec2 get-spot-placement-scores` call per
  plan, for one host in one zone (`--single-availability-zone`, target capacity 1), over the
  regions with offers (the 10 regions with the cheapest offers if there are more, the call's
  limit, named in sorted order), the scores mapped to the offers by zone id. A zone's score is
  for the set of offered types, one host of any of them, not for one offer's type. An offer
  without a score goes after the scored ones of its price, and a better score never buys a
  dearer offer. A failed call, or one with no score, leaves the tie-break by region, zone and
  type, says so in one line ("no placement scores: …") and never refuses the plan. The call
  needs `ec2:GetSpotPlacementScores` on the operator's credentials, with no Terraform change.
  Each offer's line shows its score;
- with `--instance-type <type or GPU>`, such as `g6.xlarge` or `L4`, tries the offers of that
  type or GPU only, the cheapest first, and refuses the run if there is none. The ledger keeps
  the choice as `host_choice`, and the dashboard's relaunches of the run take it too;
- fixes the spot max price at `--price-factor` (default 1.2) times that price, rounded up to a
  hundredth of a cent. With a spot bid, `--max-price <USD/h>` (a number above 0, rounded down to
  a hundredth of a cent), it leaves out every offer dearer than the bid, refuses the run if none
  is left ("no spot offer at or below the bid of … USD/h; the cheapest is … USD/h"), and the bid
  is the max price of every offer instead, in the fleet request and in the ledger entry's
  `max_price_usd`. It then reserves `--hours` plus the 10 minutes after the deadline until the
  termination schedule (below), times the max price plus the hourly rates of the 100 GiB gp3
  root volume (0.08 USD per GiB-month over 730 h) and the public IPv4 address (0.005 USD per
  hour), about 0.016 USD per hour together. It does not count the transfer between regions, a
  few tens of MB per run, nor the rates of regions that differ from these by a few percent. It
  refuses a run whose reservation is over the per-run limit, or that takes this month's cost over the monthly
  limit. The limits are the SSM parameters `/go3d/training/run-limit-usd` and
  `/go3d/training/month-limit-usd` (Terraform variables `training_run_limit_usd`, 10, and
  `training_month_limit_usd`, 30). The monthly limit is edited on the training dashboard
  (below): Terraform sets only its first value and ignores later changes. The month's cost comes
  from the ledger `training/ledger/<yyyy-mm>.jsonl` in the model bucket, with no billing lag.
  Lines are only ever appended to it: a run's entry, with its `reserved_usd`, before the launch,
  and a settlement `{"run_id", "settled_usd", "settled_at"}` once the run's cost is known. A
  settlement settles the latest entry of its run above it, and the latest settlement counts.
  The month's cost (`cloud.month_cost`, the one figure that both `cloud-run` and the training
  dashboard check and show) counts a settled entry at its settled cost and any other at its full
  reservation. Every append reads the ledger with its ETag, checks the limits on what it read
  and writes with `aws s3api put-object --if-match <ETag>` (`--if-none-match '*'` for a month's
  first entry); if another launch appended in between, the write fails with
  `PreconditionFailed` (or `ConditionalRequestConflict`, when the two writes overlap), and the
  launcher reads the ledger again and checks again, so two launches at once never both pass a
  limit that only one of them fits. This needs an AWS CLI with `aws s3api put-object
  --if-match` (2.34 has it). A launch that fails (no
  capacity, the quota used by other spot hosts) with no instance carrying the run id settles its
  entry at 0 USD, and `cloud-run` tries the next of the five offers, each checked against the
  limits again; when all fail, it exits with code 1 naming every attempt. If an instance carries
  the run id all the same, it is terminated at once, keeps the reservation, and `cloud-run` exits
  with code 1 naming it. `cloud-run` settles nothing else: the training dashboard settles a run
  that ended with its cost (below), and a run that no dashboard settled keeps its full
  reservation, the safe side. A settlement's `settled_usd` is a finite number, 0 or more; any
  other settlement line is no entry, and the ledger is refused as one with any such line. To
  correct the ledger by hand, append a settlement line with the admin profile; never remove a
  line.

`--dry-run` stops after these checks and writes and launches nothing. A refused run exits with
code 1 and names the numbers, the running host or what it excluded (when no offer is left);
options that are not valid, among them no `--commit`, `--hours` of 0 or less and loop arguments
that `promotion-loop` refuses, print the usage and exit with code 2. Other options:
`--environment staging` (the staging stack's role, parameters and bucket), `--stack-region`
(default `eu-central-1`) and `--repository` (default `https://github.com/lene/go-3.git`). The
run always uses the stack's model bucket, the one the host role may reach.

After the launch it creates a one-time EventBridge Scheduler schedule in the host's region,
`go3d-training-<run id>`, that terminates the host 10 minutes after its deadline and then
deletes itself, through the Terraform role `go3d-training-terminate` (only
`ec2:TerminateInstances` on instances with the tag `go3d-training-run`; the operator's profile
needs `iam:PassRole` on it). This ends a host whose user data never runs or dies before it
powers off. If the schedule cannot be created, `cloud-run` terminates the host at once, settles its
reservation at 0 USD and tries the next group of offers; if it is stopped before the schedule
exists (Ctrl-C or any error), it terminates the host first. A host that cannot be terminated is
named, to terminate by hand.

The host is launched by an instant EC2 Fleet request (`create-fleet`, `Type=instant`, one spot
host) per group of offers: the neighbouring offers, in the plan's order, of one region and one
GPU. AWS launches the offer of the group with the most spare capacity at the lowest price
(`price-capacity-optimized`), each at its own max price, instead of `cloud-run` trying them one
by one and learning only from each failure which pools are full. Within one GPU the cheapest per
hour is the cheapest per game, so this keeps the ranking; the L4 group of a region goes before
its T4 group where the ranking has it so. The ledger reserves the group at its highest
reservation before the request, then, in one write, settles that entry at 0 USD and appends the
reservation of the offer AWS chose. A request that starts no host (AWS answers each offer's
error, such as `InsufficientInstanceCapacity`) settles the group's entry at 0 USD, and the next
group is tried. The hosts' settings are a launch template, `go3d-training-<run id>-<group
index>`, created for the request and deleted after it. Each request has the client token `<run
id>-<group index>`, so a retried request starts no second host. The operator's credentials need
`ec2:CreateFleet`, `ec2:CreateLaunchTemplate`, `ec2:DeleteLaunchTemplate` and `ec2:CreateTags`
besides the earlier ones, and AWS creates the service-linked role `AWSServiceRoleForEC2Fleet` at
the first request (`iam:CreateServiceLinkedRole`); no Terraform change.

##### Runs with relaunches: an Auto Scaling group

`cloud-run --relaunches <n>` (0 to 20, default 0), and a launch from the training dashboard with
relaunches, starts no single host but an Auto Scaling group for the run, `go3d-training-<run id>`,
in which AWS starts a new spot host when one is reclaimed, in any zone of the group with capacity,
or waits until there is one. No dashboard has to run for it. The group gets the offers of the
first region and GPU of the plan. Its hosts share the run id, one log and one deadline: **the time
without a host counts towards `--hours`**. What keeps each limit:

| Limit | Kept by |
|---|---|
| one host at a time | the group's maximum size of 1; without Capacity Rebalancing the next host starts only after the reclaimed one is gone (AWS may overlap the two by minutes when it replaces a host that fails its status checks) |
| hours | the deadline in the user data, the same for every host, which arms `shutdown`; a scheduled action takes the group to 0 hosts at the deadline, and a one-time EventBridge schedule deletes it, with any host, 10 minutes later |
| cost | the ledger reserves the hours at the highest max price of the group before anything starts; the per-run and the monthly limit are checked on that |
| spot price | the group's `SpotMaxPrice`: the bid, or the max price of its dearest offer |
| number of hosts | each host first writes an object of its own, `training/logs/<run id>/hosts/<instance id>`, counts them and ends the group if it is one more than `n` + 1 |

The group is created empty and gets its host only once the scheduled action and the schedule
exist, so none runs without an end; a launch that fails before that deletes the group and settles
its reservation at 0 USD. The plan's next GPU is not tried: a group without capacity waits. The
goal is a generation, not a count: `cloud-run` adds `--until-generation <the latest promoted one
plus --promotions>` to the loop's arguments, unless they have it, since each host counts only its
own promotions. A commit from before 0.8.7 has no such option: its first host fails and ends the
group.

A host first reads the run's log and goes on with it. A host that is reclaimed only stops; one
that ends for any other reason (the goal is reached, a failure, exceeded rejections, the stop
marker, the deadline) also ends the group, with `aws autoscaling
terminate-instance-in-auto-scaling-group --should-decrement-desired-capacity`; the dashboard also
deletes the group of a run that is over before it settles the run. It charges 10 minutes for each
host that AWS started (`describe-scaling-activities`) and that is not in the log, and leaves a run
whose hosts all never logged at its full reservation. The Terraform change of 0.8.7 must be applied
before the first launch with relaunches: without it no host, and no schedule, can end a group. To
end a run by hand, write its stop marker (below) while it has a host; while it waits for
one, delete its group in the region that `cloud-run` printed:

```bash
aws autoscaling delete-auto-scaling-group --auto-scaling-group-name go3d-training-<run id> \
  --force-delete --region <region>
```

The launch template of a run has the same name, stays after the run's end and costs nothing. The
operator's credentials need `autoscaling:*` on the groups besides the permissions above, and AWS
creates the service-linked role `AWSServiceRoleForAutoScaling` with the first group. The role
`go3d-training` may end, and the role `go3d-training-terminate` delete, only groups with the tag
`go3d-training-run`.

##### The host

The host is a one-time spot instance that terminates when it powers off
(`InstanceInitiatedShutdownBehavior=terminate`, root volume deleted on termination) or when AWS
interrupts it. It has the instance profile `go3d-training`, the security group `go3d-training`
of its region's default VPC (no ingress, created by `cloud-run` if missing) and no SSH key;
`aws ssm start-session --target <instance>` gives a shell. Its user data
(`go3d_training/cloud_bootstrap.sh`) first arms the deadline, `--hours` after the launch, with
`shutdown`, and powers off at once if that fails. Then it installs the JDK, cuDNN 9 if the AMI
lacks it, uv and sbt, clones the repository at the commit (three tries 30 s apart, as GitHub
answers 503 now and then), pulls `s3://<bucket>/<size>/` into
`models/<size>/`, pulls the state of an earlier run of the size (below), takes the engine's
launcher of the commit from `s3://<bucket>/training/engine/<commit>.tar` if a host of the commit
kept it there, else builds it (`sbt engine/stage`, the only sbt run of the host, 97 s) and keeps
it there (454 MB, expired after 7 days; a failed upload only costs the next host the build),
syncs the training environment and runs
`promotion-loop ... --bucket <bucket> --engine <launcher> --host-syncs-state`. S3 calls go to
the bucket's region, whatever the host's. Each line of the loop, and of its steps, has after its
time the GPU's average load since the line before, `gpu <utilization>% <used>/<total> MiB`: the
loop samples `nvidia-smi --query-gpu` every 10 s (limited to 10 s) in a thread of its own
(`gpu.py`), local runs too. No GPU, or no sample since the last line, gives no field; the host's
own `go3d-training:` lines have none.

The host log (each step with its duration, the loop's output, the cause of the end) goes to
`s3://<bucket>/training/logs/<run id>.log` every 5 minutes, 3 minutes before the deadline and
at the end, also when the host is shut down or interrupted (its steps run in the background, so
the TERM trap runs at once and ends the step). The host may write only the generations (`5/`,
`7/`, `9/`), `training/logs/` and `training/state/` in the bucket, not the ledger. The run id is
`<launch time>-<size>-<commit>`, e.g. `20261209T120000Z-7-be4b25e`, and `cloud-run` prints it
with the commands to read the log and open a shell:

```bash
aws s3 cp s3://<bucket>/training/logs/<run id>.log -
```

A spot host can be reclaimed at any time, so the host mirrors the loop's unpublished state to
`s3://<bucket>/training/state/<size>/`: `selfplay/` holds the size's self-play records of every
generation (training reads those of the parent and the grandparent), `models/` a generation
promoted but not published yet (which the next publish of the size uploads; those the host pulled
from `<size>/` stay out), the candidates, the rejected candidates, the match log and the test log
of the bot series (`--bot-series`, below), which the next host pulls back. A resumed
self-play prints `playing N of M games, K recorded already` first, and then, like a resumed match,
`N unfinished games go on from their saved moves` if there are any. `<size>/` keeps only the
published generations and match log. The push is two `aws s3 sync --delete` calls, the store first, then
the larger records, each limited to 60 s, so a candidate that moved to `rejected/` or was
promoted leaves `candidates/` in the state too; hidden files and directories (a record being
written, training's staging directory) stay on the host. It runs with every log upload, 3
minutes before the deadline and at every end of the run, but only once the state is pulled, so a
run that ends earlier cannot empty it. A push that fails or times out is logged and the run goes
on. At the end the host first stops the step and everything under it (TERM, and KILL after
30 s), and the watcher's own push or upload, so that nothing writes the store or the bucket
during the last push.

Every 10 seconds the host also asks the instance metadata service (IMDSv2) for a spot
interruption notice, which AWS gives 2 minutes ahead. On a notice it logs the action and its
time, stops the loop step, pushes the state, uploads the log and powers off; a metadata service
that does not answer counts as no notice, and the log says so once. A later `cloud-run` of the
same size pulls the state after the promoted generations. Of the two match logs, which only
grow, it keeps the longer if the shorter is its start; if they diverge (say, a promotion
published from another store after the interrupted run), the pull fails, naming both, and the
run ends without a push. Then `promotion-loop` goes on where the interrupted run stopped:
self-play and the match with `--resume`, an interrupted training from the start (about 30 min
on size 9). The next host is the one that the run's Auto Scaling group starts (above), if the
operator approved relaunches with the launch, or a manual `cloud-run`, approved like any other.
The state is never cleaned up; an interrupted run counts its full reservation until a training
dashboard settles it at its cost.

Every minute the host also looks for its stop marker, `s3://<bucket>/training/control/<run
id>/stop` (`aws s3api head-object`; no object, or a 403 to a role without `s3:ListBucket`, is no
marker). The training dashboard writes it; by hand, `aws s3 cp - s3://<bucket>/training/control/<run
id>/stop` with any content. On the marker the host logs `stop requested: <the marker's time>`,
uploads the log and takes the path of a spot interruption: it stops the loop step, pushes the
state, logs `stopped: the stop marker ... is set, a later run goes on from here`, uploads the log
and powers off. The launcher's `cloud_bootstrap.sh` decides this, not the commit the host checks
out: a host launched by a launcher before the marker ignores it. The bootstrap passes `--log` and
`--engine` and `--host-syncs-state` only to a loop that has them, builds the engine only for a loop with `--engine`, and
writes the status only with a checkout that has `go3d_training/status.py`, so an older commit
runs as it did, with sbt in every step. `cloud-run` sends the bootstrap without its comment
lines, which EC2's 16 KiB limit on user data leaves no room for.

#### Public training status

A public, read-only page shows each size's run (state, stage, progress, start, elapsed time and
deadline), its latest generation with the wins of its promotion, and the month's spend against
the monthly limit, to anyone with its URL (Terraform output `status_page_url`,
`https://go3d-status-<suffix>.s3.eu-central-1.amazonaws.com/status/index.html`). It is the static
`status/index.html` of the status bucket (`infra/terraform/go3d-readonly/status/`, uploaded by
Terraform; no external script), which loads `status/<size>.json` and `status/month.json` next to
it every minute and shows "no data" for a missing one. They hold no log line, run or instance
id, region, commit, account id or bucket name (`go3d_training/status.py`):

- a cloud host writes its size's `<size>.json` with every periodic upload of its log and at its
  end, not on the way to a spot interruption or a stop, from its log and its match log (`python
  -m go3d_training.status host`, each of its two calls limited to 60 s), to the bucket that
  `cloud-run` reads from the SSM parameter `/go3d/training/status-bucket` and passes it as
  `STATUS_BUCKET`; a write that fails is logged and the run goes on, and `cloud-run` itself
  writes no status;
- the training dashboard's watcher writes, every minute, the `<size>.json` of each size whose
  latest run is local, and `month.json` (the month's counted cost, the limit and when), each when
  it changed and at least every 10 minutes; a write that fails is logged and the others go on.

The page calls a size's status stale, with the time of its last update, once that is more than
20 minutes old (twice the dashboard's refresh): a host that died without its last write, or a
local run whose dashboard stopped, otherwise shows as running.


#### Training dashboard

`training-dashboard` watches and steers the training runs from a page on this machine. It runs
with the operator's AWS profile, like `cloud-run`, and serves on 127.0.0.1 only, with no login.
It finds the checkout, its `runs/` and its `models/` itself, so it starts from the root or from
`training/`, and it builds the page (`npm ci`, `npm run build`) at its start if that is missing
or older than `training/dashboard/src`:

```bash
uv run --project training training-dashboard --profile <profile>   # http://127.0.0.1:8765/
```

The page lists every run: the cloud runs of the ledger (every month's) with their host logs and
hosts, and the local runs of `runs/`, one row per relaunch chain (a run and the runs that
relaunched it after spot reclaims, linked by the run state's `parent` and `relaunched_as`): the
chain's latest run, which expands to the earlier ones. Of each kind (cloud, local) and size it
shows the 2 latest chains and, if neither is running or done, the latest running or done one;
a running or relaunching chain and the selected run's always show, unless a filter leaves them
out. The older chains fold away under "archived (n)", closed at first; `/api/runs` still lists
every run. A size select (all, or each training size of the defaults) and an outcome select (all,
or each outcome of the chains' latest runs) narrow the shown and the archived chains alike by
their latest runs, the chains that always show too, after the archive is chosen; the choice stays
across the polls until the page is reloaded. With no chain left the list says "no run matches",
and with only archived ones left, how many are archived. A row is labelled with the run's start
(UTC), size and commit, the run id on hover, and shows its kind, outcome
(waiting, booting, running, done, stopped, reclaimed, failed, deadline, exceeded rejections or
stalled), the step
it is at (the loop's last step line), the games of that step (from `N of M games played` and a
resumed self-play's
`playing N of M games, K recorded already`; the epochs of a training), the elapsed time, the
cost so far (elapsed hours times the max
price plus the overhead of the ledger entry, not the spot price at the launch, since AWS bills each
hour's spot price up to the max price; the settled cost of a settled run) and its attempt, "attempt
n of m", its place in the chain of the most its relaunches allow. A run with an Auto Scaling group
is one row for all its hosts: it is waiting while the group has no host, its cost counts only the
time of its hosts (each from its first log line, plus 10 minutes for its start and end), and its
attempt is the host it is at. A cloud run without a log is booting; a host gone without a last line ended at its deadline if its log went up within 10 minutes
of it, else it failed. A run's detail has the last 200 lines of its log, refreshed every 30 s, as a
table of local time, GPU load and text (loop and host lines by default, raw output hidden, with a
search), and the matches of its size that finished during it (the
state's match log in the bucket for a cloud run, the store's for a local one). The page also shows
the 5 cheapest spot offers with their placement scores (surveyed on the first request and on each
refresh; a failed survey keeps the last list and shows the error, and one without scores says why)
and the month's figures: what its runs reserved, what the settled ones cost, and what remains of the
monthly limit after the month's cost, the figure that the limit check counts (above). The API reads
the bucket at most every 30 s, so an open page costs a few S3 and EC2 read calls a minute.

What the page does, through `cloud.py`:

- Launch: the size, branch, commit, hours, loop arguments, relaunches and an optional spot bid in
  USD/h, `cloud-run`'s `--max-price` (the form sends it as `max_price_usd`, left out when empty; a
  bid that is no number above 0 is refused), and an optional GPU, L4 or T4 (`host_choice`,
  `--instance-type`), for the launch and its relaunches; each shows its cheapest price and best
  placement score of the last spot survey (`/api/prices`, `gpus`). The loop arguments, in the
  launch and the local form, are a number field for each of `--promotions`, `--max-rejections`,
  `--selfplay-games`, `--match-games`, `--threshold`, `--simulations` and `--parallel`, which
  starts at its default (the promotions and max rejections in view, the others in the folded
  "advanced options"), and an "advanced" text for the others: the defaults and help texts come
  from the loop's parser (`loop_options` in `/api/defaults`), so the page holds no copy. The form
  sends `--promotions`
  and the fields that differ from their default, then the advanced text, as `loop_args`; the page
  refuses promotions that are not 1 or more, and an option that is a field and in the advanced
  text (an abbreviation of one field counts), and the server checks the rest as before. A launch
  of a size goes on from its state (`training/state/<size>/`) and its published generations
  (`<size>/`), as a relaunch does. The plan shows the deadline next to the reservation: the local
  time `hours` from now if confirmed now (the host's deadline counts from its launch), or `hours`
  after it starts if queued. The branch select lists the repository's branches on GitHub, master
  first (`GET /api/branches`, asked of GitHub without a token at most every 5 minutes; a refusal
  such as a used-up rate limit shows instead, and master still launches).
  Without a commit, plan takes the head of the branch on GitHub, and a queued launch the head as
  it is when it starts; a commit given overrides the branch, stays pinned, and must be on GitHub,
  which plan asks before
  anything is spent, since the host clones it from there. Plan runs `cloud-run`'s checks
  (generation 0, offers, limits, ledger) and shows the offers, the reservation and the month
  with it, or the refusal; confirm plans again and launches as `cloud-run` would, on the offers
  shown at the same or a lower price only (else nothing, and the page asks to plan again). A
  plan expires after 10 minutes. Launches and relaunches run one at a time; the page lists them
  with what `cloud.py` reported.
- Queue: one host runs per size. A plan for a size that is busy (a host of the size runs, a run
  of the size waits for its relaunch or is being relaunched, launches of the size are queued
  already, or a queued one started in the last 10 minutes) says what it queues behind, and
  confirming it adds an entry to `training/control/queue.json` in the bucket instead of
  launching: its options, whether a commit was given, its branch, its relaunches and the highest
  reservation of the offers shown, which the page names. Every write of the queue is conditional
  (`cloud.rewrite`), so two dashboards lose no entry. The job list of every dashboard shows the entries ("waiting"), each with a cancel,
  which removes it conditionally (one that has started is "not queued" any more). Every minute
  the watcher takes the oldest entry of each size whose ledger runs have ended, whose relaunches
  are done, and on which no host runs (asked of every region then), out of the queue, by a
  conditional removal that also records the start, so that of two dashboards one starts it and
  the next entry of the size waits 10 minutes for its host to show. Then it plans the launch
  again, on its branch's head as GitHub has it then if no commit was given (master for an entry
  queued before entries had a branch; GitHub not answering
  leaves the entry queued until the next pass), and starts it only on the offers that reserve at
  most that highest reservation, within the limits as the ledger has them then. (Up to 0.8.1 the
  first offer's reservation was the most: the other L4 offers cost more per hour, so they were
  left out, the first one too once its price rose, and the T4 was taken.) A launch queued with a
  spot bid keeps it and starts on the offers at or below it at their price then (each reserved at the bid), within the limits; with none under the bid the job fails with
  the refusal.
  Otherwise the launch is a failed job with the reason, and the entry does not return. Queued
  launches start only while a dashboard runs; `cloud-run` refuses a busy size as before.
- Monthly limit: the Month panel sets the SSM parameter `/go3d<suffix>/training/month-limit-usd`
  (`ssm put-parameter --overwrite`) in the stack's region, which `cloud-run`, plans and queued
  launches read. The dashboard refuses a value that is not a number, or that is below the per-run
  limit or what the month counts already (settled plus reserved, rounded up to a cent), and
  writes nothing then; after a write its panel and its next plan show the new limit at once, other
  running dashboards within the 5 minutes they keep the limits.
- Stop: a cloud run's stop marker (above), or, for a run whose group waits for a host, the
  deletion of the group and a last line in the run's log; 3 minutes after the marker, a host that has not logged the stop
  is named with the command to terminate it by hand (which loses the state since its last push).
  A local run gets TERM to its process group. Both go on from there in the next run.
- Local start: `promotion-loop` with the size and loop arguments and `--bucket <model bucket>`,
  its log `runs/<run id>.log`, the dashboard's profile and the stack's region in its environment:
  it goes on from the size's state in the bucket, pushes its own and publishes its promotions like
  a host. Refused while a local run runs, or while a cloud run of its size runs, naming it.
- One run per size: a cloud plan of a size that runs locally is refused (not queued), naming the
  local run, and so is its confirmation and its launch if the local run started after the plan;
  a queued launch or a relaunch of such a size waits until the local run has ended. Only this
  dashboard enforces it, from the local runs of its own `runs/` and the cloud runs of the
  ledger: `cloud-run`, a loop started from a shell, and a dashboard on another machine do not
  see the other's local runs.
- Relaunches: a launch with relaunches starts an Auto Scaling group (above), in which AWS starts
  the next host; their number is fixed at the launch, and the dashboard relaunches none of its
  hosts. The rest of this entry is about a run without a group, launched before 0.8.7 or with 0
  relaunches, that has got some on its page: the number of times it is launched again once
  reclaimed. A run whose log has the spot
  interruption line, and only such a run, is relaunched once its host is gone, with the commit
  and loop arguments of its ledger entry, through the same plan and launch. It keeps a spot bid
  that the operator gave the run, so no dearer offer is tried; without one its max price is the
  offer's price at each try times `--price-factor` (a max price in the ledger other than 1.2
  times the spot price counts as a bid). It gets the hours and `--promotions` of the chain's first
  run less those that the chain's runs used and achieved, so all of them together keep to what
  was launched; with under half an hour or no promotion left there is no relaunch, and the page
  says why. Every try leaves out the offer the run was reclaimed from, the `instance_type` and
  `availability_zone` of its ledger entry, unless it is the only usable one: then its log says
  "only the reclaimed <type> in <zone> is usable: relaunching there". The zone's other types stay,
  since each has its own spot capacity. A launch that is no relaunch keeps every offer. The new run
  inherits the count with one more used. A run stopped from the page, or one followed by a later
  run of the same size and commit (launched again by hand), is not relaunched. Without capacity
  (or any other refusal or failure) it is tried again every 20 minutes, 9 times at most, then the
  page says it gave up. Before anything is spent, the dashboard claims the relaunch by creating
  `training/control/<run id>/relaunch` in the bucket with `--if-none-match '*'`, naming itself
  (its machine and its `--runs` directory, so that it keeps the claim across its own restarts)
  and the time of the try, which it refreshes on every try. A dashboard that finds another's
  claim does not relaunch, and its job says the relaunch is "claimed by another dashboard"; a
  claim not refreshed for 40 minutes (two tries) is a dashboard's that is gone, and the next
  dashboard that finds the run due takes it over (with `--if-match`, so of two only one does)
  and goes on with the tries. So two dashboards on one bucket relaunch a run once. A failed
  claim or read of the run's state counts as a try; a claim another dashboard holds does not.
  The watcher runs in the dashboard's process, every minute: these relaunches and queued
  launches work only while a dashboard runs.
- Settling: every minute the watcher also appends a settlement to the ledger for each cloud run that
  ended, with its cost as the page shows it (its elapsed time at the max price plus the overhead, so
  a settled run never counts below its bill for the time logged), once (the append checks that the
  run's entry is not settled yet, so two dashboards settle it once). It settles a run only once its
  end can no longer change: when its host logged its last line, or 20 minutes after its deadline,
  when the termination schedule has ended its host; a run whose host is gone without a last line
  counts its reservation until then. A run is settled in the ledger of the month it was launched.

The generations panel lists, per training size, every promoted generation of the local store and of
the bucket (`<size>/<g>/`), and where it is: its promotion match (the candidate's wins, the games
and the attempt) and its rejected attempts, from the match logs of the store, the bucket and the
cloud state; the losses of the last training epoch, the policy and value gain (how far the kept
epoch's held-out losses are below those of a network that knows nothing), the records and the komi
from its `training.json` (the komi of generation 0 from its model; "—" where there is none); its test
matches; and its rating. The rating is a Bradley–Terry fit on the Elo scale, made again on every
refresh, over every game of the match logs and the test logs: the players are the generations, the
bots (each list of strategies is one) and the rejected candidates (each a network of its own, so
their games do not move the generations), generation 0 is 0, and each pair that met counts one
virtual drawn game, so that a sweep has a finite rating. A player without a game linking it to
generation 0 has none.

For a size without generation 0 in the bucket (as read; none is offered while the bucket cannot be
read), the panel offers "create generation 0", `POST /api/generations/<size>/zero`. It is refused
for a size that is not a training size, naming the list, and for one whose
`<size>/0/model.onnx` the bucket has ("size 9 has generation 0 already"), and while such a job of
the size is queued or running. Otherwise a job in the launches' list, with their worker, runs
`python -m go3d_training.export --size S --generation 0 --out <models>` in `training/`, the
contract's defaults (6 × 64, komi 4.5, seed 0), and then `go3d.engine.PublishModels --size S
--bucket <model bucket>` in the checkout, with the dashboard's profile: through the engine's
launcher if the checkout has staged it (`sbt engine/stage`), else through sbt. Both steps' lines
show in the job, and a failure of either ends it with the step's output; a step still running
after 15 minutes (an sbt waiting for its boot lock) is killed and fails the job. The job runs on
the launches' worker, one job at a time, so relaunches that fall due and queued launches whose
size is free wait until it has ended, 30 minutes at most. A local generation 0 is never removed
or overwritten: one that the local store has already, as after a failed publish, is published
without an export by the next try, and one without its `model.onnx` or its `model.pt` (an export
killed midway) is refused, naming its directory, until it is removed. Once it is in the bucket,
the size plans and launches like any other; a plan of a size without one is refused, naming
"create generation 0".

A test match from the page plays a generation of the local store against bots or another local
generation (the page offers only those), and appends its line to the test log, which the row and
the rating then show:

- on the engine (the default): `Versus` through sbt, `--parallel` games at a time on `--device`,
  results only;
- on a server, for up to 10 games: the dashboard exports the engine's classpath with sbt once,
  starts a `GoServer` on a free port of `--host 127.0.0.1` with `--save-dir ../runs/test-games`,
  creates each game at the generation's komi, and plays it with two `BotClient`s
  (`--strategy model:<g>` with the store and the simulations for a generation, `--seed` from the
  match's seed for both), one game after the other, each a minute after the end of the game
  three before it, the server's rate limit. The page lists each game's id with its replay command; serve the
  saved games with `sbt "runMain go3d.server.GoServer --save-dir runs/test-games"` in the
  repository root and run `sbt "runMain go3d.client.GDXClient --server localhost --port 6030
  --game-id <id> --replay"`.

The bot series measures how strong a promoted generation is: a test match against each bot of a
fixed set (`go3d_training/series.py`, `BOTS`: 10 games each at 100 simulations, on the engine),
whose lines the rating fit takes in like any test match. The Generations panel offers it for the
newest local generation after generation 0 that has not played every bot, as the button "play bot
series", and queues one test match per missing bot when you press it (`POST /api/series/<size>`);
nothing plays by itself on this machine, since the games load it. Once the newest generation that
played the whole series won 90% of its games against every bot (`SATURATION`), the series tells
no more and is not offered for later generations; a test match can still be started by hand. The
panel charts, per size, the rating (Elo: 400 points apart is 10 to 1 odds, generation 0 at 0), the
final loss (policy plus value loss on the games trained on, in the last epoch) and the win rate
against the bots, over the generations. A cloud host plays the series with `promotion-loop
--bot-series`, which a launch passes in its other options: first for the size's latest promoted
generation if it has not played every bot, then after each promotion. Its lines go into the
host's test log, which the host keeps in the size's state (`training/state/<size>/models/
tests.jsonl`); the panel, its offer and the charts take them in with this machine's test log,
each line once. A local loop never pulls that log over this machine's, nor pushes over it, and a
host never sees this machine's: it plays again a series that this machine played for the latest
generation. A local run started from the dashboard refuses `--bot-series`.

Test matches run one at a time, in a worker of their own, with the output of their processes in
`runs/tests/<job id>.log`, whose last lines the page shows. A stop sends TERM to the process group
of each of the match's processes (KILL after 20 s), and the match logs nothing; a failed one shows
its last lines. Stopping the dashboard stops its test matches.

What the dashboards keep of a cloud run (its relaunches allowed and used, the relaunch tries, its
stop request) is in the bucket, `training/control/<run id>/state.json`, so every dashboard on every
checkout sees the same. The dashboard reads the listing of `training/control/` at most every 30 s
and a state only when its ETag changed, and writes a change through at once, conditional on the
state it changed (re-read and retried if another dashboard wrote in between). On its start it copies
the state of each cloud run in its `runs/dashboard.json`, where the dashboards kept it before, that
has none in the bucket yet; the file stays, and keeps the stop requests of the local runs. A
dashboard that cannot copy it does not start. One dashboard at a time uses a `--runs` directory: a
second one, even on another port, refuses to start (the lock `runs/.dashboard.lock`), since both
would start and stop the same local runs and share one name in the relaunch claims. Options:
`--port` (default 8765; 0 takes a free one), `--profile`, `--environment`, `--stack-region`,
`--repository` (where sbt runs and the commit comes from, default the checkout's root), `--runs`
(default `runs/` of the root), `--models` (default `models/` of the root), `--static` (the built
page, default `training/dashboard/dist`, built if stale), and for the test matches
`--sbt` (default `sbt`), `--device` (default `cuda`) and `--parallel` (default 32).

Upgrading from a dashboard that kept its state in `runs/dashboard.json`: stop every older
dashboard on the bucket first, on every checkout and machine. An older dashboard writes the
ledger as a whole (`aws s3 cp`), so it drops the lines appended since it read it, and relaunches
without a claim; an older `cloud-run` refuses every launch once the ledger has a settlement line
(it reads that line as an entry without `reserved_usd`). Update every checkout that launches
before the first settlement.

A request that changes something needs the dashboard's header and a JSON body, and a request for
another host name is refused, so another site's page in the browser cannot act on it.

The page is Svelte 5 with TypeScript, built by Vite, in `training/dashboard/`; the CI job
`Training dashboard (front end)` runs its lint, type check, unit tests and build:

```bash
cd training/dashboard
npm ci
npm run lint      # ESLint
npm run check     # svelte-check: TypeScript and the components
npm test          # Vitest, with coverage
npm run build     # dist/, which training-dashboard serves (and builds itself if it is stale)
npm run dev       # a page with hot reload on Vite's port, the API of a dashboard on 8765
```

### Docker
```bash
# Build Docker image
docker build -t ghcr.io/lene/go-3/server .

# Run server in Docker
docker run --net=host --env PORT=6030 --env SAVE_DIR=saves -t ghcr.io/lene/go-3/server:latest
```

## CI workflows

- `ci.yml`: tests, coverage ratchet, benchmarks, version/changelog checks, deployable and Docker
  image (`ghcr.io/lene/go-3/server`), Trivy container scan and gameplay tests
  (`ci/test-gameplay.sh`)
- `release.yml`: after CI passes on master, creates the tag and GitHub release for a new version
- `mirror-to-gitlab.yml`: replicates branches and tags to GitLab

Every PR that bumps the version adds a `CHANGELOG.md` entry for it, dated the day it merges, and
a compare link; the `Changelog is updated` job fails without them.

The `Check coverage` job compares statement coverage of root and `engine` together
(`coverageAggregate`) against the last successful master run and fails if it drops by more than
0.1 percentage points (`COVERAGE_TOLERANCE` in `ci.yml`). It runs the test suites serially
because they share global state, and prints the files with the most uncovered statements
(`ci/coverage_summary.py`).

Rendering-only classes in `go3d.client.gdx` (`GobanDisplay`, `GeometryBuilder`,
`Go3DInputController`, `GDXResources`, `ParticleMarker`) need an OpenGL context, so they are
excluded from coverage (`coverageExcludedFiles` in `build.sbt`). See `ReplayState.hudLines` for
the pattern of keeping logic in testable classes.

The `Check warnings` job compiles main and test sources and fails if the number of compiler
warnings (WartRemover, `-Wunused`, deprecations) is higher than on the last successful master run;
`ci/warning_summary.sh` prints them by kind and file (see STATIC_ANALYSIS.md and issue #143).

Every sbt step in CI and in the Dockerfile runs through `ci/sbt-retry.sh`. Maven Central answers
bursts from the shared runner IPs with HTTP 429 and no `Retry-After`, so when sbt fails with a
download error the script waits 2, 5 and 10 minutes and tries again; a compile error or a failing
test fails at once. The `CI scripts` job runs its self-test (`ci/test-sbt-retry.sh`) and fails
on an sbt step that does not use it. `.github/actions/setup-jvm` caches the coursier, ivy and sbt
directories with `coursier/cache-action`, which falls back to the newest earlier cache, so a PR
that bumps the version in `build.sbt` starts from master's cache. All jobs share one cache, and
only those with the `engine: true` input save it: they resolve every dependency, ONNX Runtime
included, in a retried `update` step before their tests. A job that saved a smaller cache would
spoil the fallback, which takes any `coursier-` cache of the PR before trying master's.

## Testing and development workflow

### Starting a game session

Start the server, create a game, register both players and make moves via curl as described
in [HOWTO-PLAY.md](../HOWTO-PLAY.md). To watch as an authenticated player (shows the
cursors), start the GDX client with the player's token:

```bash
sbt "runMain go3d.client.GDXClient --server localhost --port 6030 --game-id GAME_ID --token TOKEN1" &
```

### Taking screenshots for analysis

Use `scrot` to capture the screen:

```bash
# Take full screen screenshot
scrot /tmp/screenshot.png

# Take screenshot with 3 second delay (useful for capturing menus)
scrot -d 3 /tmp/screenshot.png

# Take screenshot of focused window only
scrot -u /tmp/screenshot.png
```

To analyze one with Claude Code: take the screenshot, then load it with the Read tool
(`Read("/tmp/screenshot.png")`). It can show the 3D board state, cursor positions and colors,
stone placement and UI elements.

### GDX client cursor system

The GDX 3D client shows two cursors when authenticated:

- **Green cursor**: Marks the player's own last move
- **Red cursor**: Marks the opponent's last move
- Both cursors are wireframe spheres (1.1x stone size) positioned at grid intersections
- Cursors only appear when client is authenticated with `--token`
- Watch-only clients (no token) see no cursors

Implementation details:

- Green cursor color: `ColorAttribute(0.2, 0.5, 0.1)` - greenish
- Red cursor color: `ColorAttribute(0.5, 0.1, 0.1)` - reddish
- Both use `GL20.GL_LINES` rendering mode for wireframe appearance
- Position calculated with board-centering offset: `-(boardSize+1)/2`
- Uses `setToTranslationAndScaling()` for absolute positioning (not additive `translate()`)

### Common test scenarios

#### Testing cursor positioning
```bash
# Create game and register both players
GAME_ID=$(curl -s http://localhost:6030/new/5 | jq -r '.id')   # add ?komi=6.5 for another komi
BLACK_TOKEN=$(curl -s "http://localhost:6030/register/$GAME_ID/@" | jq -r '.authToken')
WHITE_TOKEN=$(curl -s "http://localhost:6030/register/$GAME_ID/O" | jq -r '.authToken')

# Start GDX client as Black
sbt "runMain go3d.client.GDXClient --server localhost --port 6030 --game-id $GAME_ID --token $BLACK_TOKEN" &

# Make moves and take screenshots
curl -s -H "Authentication: Bearer $BLACK_TOKEN" "http://localhost:6030/set/$GAME_ID/3/3/3"
sleep 2
scrot /tmp/after_black_move.png

curl -s -H "Authentication: Bearer $WHITE_TOKEN" "http://localhost:6030/set/$GAME_ID/4/3/3"
sleep 2
scrot /tmp/after_white_move.png
```

#### Testing bot vs bot game
```bash
# Start two bots playing each other
sbt "runMain go3d.client.BotClient --server localhost --port 6030 --size 5 --color @ --strategy closestToCenter" &
sbt "runMain go3d.client.BotClient --server localhost --port 6030 --game-id GAME_ID --color O --strategy random" &
```

### Debugging tips

- Check client output for cursor rendering: `grep "rendering.*cursor"` in sbt output
- Verify player color is set: Check `client.playerColor` is `Some(Black)` or `Some(White)`
- Check move history: `curl -s http://localhost:6030/status/GAME_ID | jq '.game.moves'`
- Monitor server logs for authentication issues

## Common patterns

When adding new client features:
1. Extend `InteractiveClient` trait
2. Implement `mainLoop(args: Array[String])`
3. Use `BaseClient` for server communication
4. Handle authentication tokens for move requests

When adding new bot strategies:
1. Add strategy case in `SetStrategy.narrowDown`
2. Implement method returning `Seq[Position]`
3. Use `bestBy` helper for ranking positions by metric

When adding new server endpoints:
1. Add route pattern in `GoHttpService.goService`
2. Create handler class extending `BaseHandler` or `MakeMoveTrait`
3. Implement `response` method returning `IO[Response[IO]]`
4. Add authentication check if needed
