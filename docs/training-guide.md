# Training guide

How to train a board size with the training dashboard, from generation 0 to a judged generation.
This guide is the operator's path; every option, file and rule is in the reference,
[development.md](development.md), which the sections below link to. Why spot GPU hosts, which
GPUs and what they cost: [host-evaluation.md](host-evaluation.md).

## Before the first run

- The Terraform stack is applied (`infra/terraform/go3d-readonly/`), and you have an AWS profile
  with the operator's rights.
- Start the dashboard from the checkout. It serves on 127.0.0.1 only, with no login, builds its
  page if that is missing or stale, and keeps running until you stop it:

  ```bash
  uv run --project training training-dashboard --profile <profile>   # http://127.0.0.1:8765/
  ```

- Queued launches start only while a dashboard runs: keep one running for as long as one should
  start. A run launched with relaunches needs none: AWS starts its next host.
- Sizes 5, 7, 9, 11 and 13 can be trained. A size needs its generation 0 in the model bucket
  before its first launch: "create generation 0" in the Generations panel exports and publishes
  it, and the "Launches and generation 0" list follows the job. Another size is a change to the
  code, not to a setting ([Training (Python)](development.md#training-python)).

## Launch a run

"Launch a cloud run" plans a run; nothing is spent until you confirm the plan.

- **what**: the size, and the branch whose head the run gets as GitHub has it when you plan (or
  when it starts, if it is queued). A commit, which must be pushed, overrides the branch.
- **how long**:
  - hours (default 18): the run's deadline. It ends then, with its state saved.
    Waiting for a free host counts towards the hours.
  - relaunches (default 3, at most 20): how many more hosts AWS may start after spot reclaims,
    fixed at the launch. With 0, the run ends at a reclaim, and the launch fails if there is no
    free host.
  - spot bid (optional): the most a host may cost per hour. Without one, the max price is the
    offer's price times 1.2.
  - GPU (optional): L4 or T4 only, for the launch and its relaunches. Without one, the dashboard
    takes the host with the lowest cost per game. An L4 plays about 2.9 times as many games an
    hour as a T4.
- **loop**:
  - promotions: the goal, the number of generations to promote.
  - max rejections (default 5): a candidate rejected this many times, also by earlier runs, ends
    the run with "exceeded rejections".
  - advanced options: the games of a self-play batch (200) and of a match (100), the threshold
    (55 wins of 100; games and threshold double from a candidate's second attempt on), the
    simulations per move (200) and the games played at once (32). Keep
    the batch size the same across the runs of a size. Any other option of `promotion-loop` goes
    into "other options", such as `--bot-series` (see [Judge strength](#judge-strength)).

"plan" lists the offers with their prices and placement scores, the reservation, the deadline
and what the month counts with this run. A plan expires after 10 minutes. "confirm" starts the
host; the run shows in "Runs" a few minutes later.

The plan is refused when the reservation is over the per-run limit or takes the month over its
limit (see [Budget](#budget)). The details are in
[Cloud training](development.md#cloud-training) and
[Training dashboard](development.md#training-dashboard).

## Queue a run

One host runs per size, local or cloud. A launch confirmed for a size that is busy, or waits for
a relaunch, is queued in the bucket instead: the job list shows it as "waiting", with a cancel.
Every dashboard on the same bucket sees the queue. Once the size is free, the watcher plans the
launch again (on the branch's head then, unless a commit was given) and starts it on the offers
that reserve at most the amount on the confirm button, that of the dearest offer shown. With a
bid, it starts only on offers at or below it. Queued launches of one size start in the order you
confirmed them.

## Follow a run

- **Runs**: one row per run with all its hosts. A row shows the outcome, the step the
  loop is at, the games of that step, the elapsed time, the cost so far and "run n of m" of its
  relaunches. Filters narrow the list by size and outcome; older chains fold away under
  "archived".
- **Run detail** (click a row): the run's promotion matches and its log, which follows the host
  while it runs.
- **Generations**: each size's promoted generations, their matches, ratings and charts.
- **Status page**: a public read-only page with each size's run, its latest generation and the
  month's spend (Terraform output `status_page_url`). It reloads every minute; a host updates
  its size every 5 minutes and at its end, the dashboard a local run's size and the month when
  they change, at least every 10 minutes
  ([Public training status](development.md#public-training-status)).

## Outcomes and what to do

| Outcome | What happened | What to do |
|---|---|---|
| running, booting | the host works | wait |
| waiting | no host is free, AWS starts one as soon as one is | wait, or stop the run |
| done | the goal's promotions are reached | judge the new generations |
| deadline | the hours ran out, state saved | launch the size again to go on |
| reclaimed | AWS took the host of a run without relaunches back | launch the size again to go on |
| stopped | you stopped it from the page | launch the size again to go on |
| exceeded rejections | a candidate reached max rejections | see below |
| stalled | 3 or more candidates lost, and more games are not expected to help | see below |
| failed | an error, named in the log's last lines | fix the cause, launch again |

A candidate that lost narrowly usually needs more self-play: after "exceeded rejections", launch
again with a higher max rejections, so that further batches are played for it, or with more games
per batch.

After "stalled", more of the same is not expected to help. The run's end line names the likely
causes; the training needs another recipe
([The promotion loop](development.md#the-promotion-loop)). A launch without one plays one more
attempt per run, and a promotion may then be luck.

## Reclaims, relaunches and resuming

A host saves the size's state to the bucket (`training/state/<size>/`: self-play records,
candidates, matches in progress, promoted generations not yet published, the bot series' test
log) every 5 minutes, on a spot interruption notice (2 minutes ahead), 3 minutes before its
deadline and when it ends. Games in progress are saved move by move, and a resumed match or
self-play batch goes on from their saved moves. An interrupted training of a candidate starts
over (about 30 minutes on size 9).

- **Reclaim**: AWS starts the run's next host, with the same GPU, in any zone of the region that
  has one; until then the run waits. Its deadline and goal stay the same, so waiting costs hours
  but no money. After its last relaunch the run ends at the next reclaim.
- **Runs from before 0.8.7**, and those with 0 relaunches that got some on their page, have no
  such group: a dashboard relaunches them, while it runs, trying every 20 minutes, 9 times at
  most.
- **Resume after a deadline, a stop, a failure or exceeded rejections**: launch the same size
  again. Every launch of a size goes on from the size's state and its published generations. A
  host that died without a notice loses at most the last 5 minutes of its games, or the training
  under way.

The rules: [Training dashboard](development.md#training-dashboard) (Relaunches) and
[Cloud training](development.md#cloud-training).

## Budget

- Each launch reserves its hours plus 10 minutes, times its max price plus about 0.016 USD an
  hour for the disk and the public address. Once its end is final (its last log line, or 20
  minutes after its deadline), the run is settled at its elapsed time at the max price plus that
  overhead: at least its bill, since AWS bills the spot price up to the max price.
- The per-run limit (10 USD by default) and the monthly limit are SSM parameters. "Cloud budget
  this month" shows the month's settled and reserved cost and sets the monthly limit.
- Every reservation and settlement is a line in the ledger, `training/ledger/<yyyy-mm>.jsonl` in
  the model bucket, so the month's cost has no billing lag.
- "Spot prices" lists the cheapest offers of the last survey, each with its region, zone, host
  type, price and placement score; the launch form's GPU select shows each GPU's cheapest price
  and best score.

## Judge strength

- **Promotion**: a candidate is promoted when it wins more than the threshold (55) of its match
  games (100) against its parent. From the second attempt on it needs more than 110 of 200, so that
  repeated attempts do not promote an equal player by luck. A match stops once the candidate has
  won more than 60% of its games or lost half of them. The run detail and the Generations panel
  show every match.
- **Charts** (Generations panel, per size): the rating (Elo, generation 0 at 0), the final loss
  (policy plus value loss on the games trained on, in the last epoch) and the win rate against the
  bots (every test match against a bot, the bot series' among them), over the generations.
- **Gain** (Generations panel, per generation from 0.8.3 on): how far the policy and the value loss
  on held-out games are below those of a network that knows nothing. A gain near 0 means that the
  network has learned nothing that holds for games it has not seen, whatever its final loss says.
- **Test matches** ("Test match" panel): a local generation against bots or another local
  generation, on the engine, or on a game server for up to 10 games that you can replay in the
  3D client ([Test matches](development.md#test-matches)).
- **Bot series**: 10 games at 100 simulations against each of three fixed bots. The Generations
  panel offers "play bot series" for the newest local generation that has not played every bot,
  unless the newest generation that played the whole series won 90% against every bot; it plays
  on this machine. A cloud
  run with `--bot-series` in its other options plays it on the host, first for the size's latest
  generation if it has not played it, then after each promotion. Its results reach the charts
  and the offer through the size's state in the bucket. A host does not see the series played
  on this machine, so it plays again those of the latest generation.
- **Model bots**: `BotClient --strategy model:<g>` plays only a game at the komi its model was
  made at (the Generations panel shows it) and refuses any other ([Engine](development.md#engine)).

## Local and cloud

"Start a local run" runs the same loop on this machine, with the same loop options, from the
size's state in the bucket, and saves and publishes like a host. One run per size holds across
both: a local run of a size refuses a cloud plan of that size, and queued launches and relaunches
of the size wait for it. A local run refuses `--bot-series`; play the series from the
Generations panel instead.

## Success signal of 0.8.0

Checked at 0.7.118 on 2026-12-22 from the published match logs (`<size>/matches.jsonl`): every
promoted generation beat its parent, with more wins than the threshold, and no generation is
missing.

| Size | Promoted generations | Fewest wins of a promotion |
|---|---|---|
| 5 | 1 to 30 | 56 of 100 |
| 7 | 1 to 24 | 56 of 100 |
| 9 | 1 to 9 | 56 of 100 |
| 11 | 1 | 95 of 100 |
| 13 | 1 | 74 of 100 |

The latest generation of size 7, 24, played a full game on the staging API (the Lambda at
0.7.118) through `BotClient` on 2026-12-22: `--strategy model:24 --simulations 100` as Black
against `--strategy maximizeOwnLiberties` as White, at the generation's komi of -0.5. The game
ended normally on the server, with the model as Black ahead 180 to 129 in area.

Again for the release on 2026-12-23, with the staging Lambda at the server code of 0.8.0 (master
at 0.7.120, which differs from 0.8.0 only in its version) and the model loaded from the bucket
(`--model-store s3://<bucket>`): the same players and settings, game `yz6u0m`, ended normally
after 342 moves, with the model as Black ahead 179 to 145.
