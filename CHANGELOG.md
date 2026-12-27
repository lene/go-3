# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). This file starts at
0.7.83; earlier history is in the git log and the
[GitHub releases](https://github.com/lene/go-3/releases).

## [0.8.9] - 2026-12-27

### Fixed

- Training exchanges the colours of half the samples, drawn at random in each epoch: the plane that
  names the colour, and the value as if the komi counted for the other player. Until now Black's
  moves trained the network only as Black and White's only as White, so it became two players, and
  the lead of one grew with each generation: on size 9 White won 88% of the matches of generation
  14. Generations trained before this version keep their imbalance.

### Changed

- Size 9 trains 2 epochs on 75% of the positions each, with a weight of 0.1 for the value loss,
  instead of up to 10 on 12.5% with a full one. The value loss made training stop before the network
  had learned much from the moves. `train-generation --value-weight` sets the weight, which
  `training.json` keeps. Rejections of the training before do not count towards a stall.

## [0.8.8] - 2026-12-26

### Added

- The match log and the progress file of a match keep the margin of each game.
- `go3d.engine.Match --komi <k>` plays a match at another komi than the candidate's, and
  `promotion-loop --first-match-komi <k>` sets that of a size's first match.

### Changed

- The promotion loop plays each match at a komi fitted to the margins of the match before, so that
  Black and White win about equally often. The candidate's komi, fitted to self-play with its root
  noise, let White win 88% of the last size-9 matches, which then hardly measured strength. The
  komi of the models, self-play and training do not change. A run launched from an older commit
  still plays at the candidate's komi.

## [0.8.7] - 2026-12-25

### Added

- `cloud-run --relaunches <n>`, and a launch from the training dashboard with relaunches, starts
  an Auto Scaling group for the run: AWS starts the next spot host after a reclaim, in any zone of
  the region with capacity, or waits for one. The hosts share one deadline, reservation and log,
  and the time without a host counts towards the hours. Until now a dashboard had to run to
  relaunch a reclaimed run, and gave up after 9 tries without capacity.
- `promotion-loop --until-generation <g>` ends the loop once generation g is promoted.
- The dashboard shows a run without a host as "waiting", and which of its hosts a run is at.

### Changed

- The number of relaunches is fixed at the launch. The dashboard relaunches only runs without a
  group, such as those from before this version.
- Before the first launch with relaunches, apply the Terraform stack (two new permissions) and
  restart every running dashboard: an older one does not know groups and may settle such a run
  while it waits for a host.

## [0.8.6] - 2026-12-25

### Changed

- A promotion match stops as soon as it is decided: when the candidate has won more than 60% of the
  match's games, or lost at least half of them, and the games left cannot change whether it is
  promoted. The games being played then are given up. Until now every match played all its games,
  also when the result was certain long before.
- In the match log, `games` is the number of games that finished, and the new `planned_games` the
  number the match was started with. The stall rule scales the threshold to the games played.

## [0.8.5] - 2026-12-24

### Added

- The promotion loop notices when the candidates for a generation have stalled: at least 3 that were
  trained with the recipe in use lost, and their games together show that more of the same would
  promote one only by luck. The best of them then plays the generation before its parent, and the
  loop ends with exit code 1 and the likely causes, which the training dashboard shows as the
  outcome "stalled". Until now it went on until `--max-rejections`.
- `Versus --attempt A` plays test matches with a rejected candidate, and the test log's lines for
  such matches have an `attempt`. They count for the candidate's rating, not the generation's.

## [0.8.4] - 2026-12-24

### Changed

- Size 9 trains with a learning rate of 1e-4 and a convolutional policy head, which weighs every
  point alike, in place of 1e-3 and the flat head. With the old recipe its policy learned nothing
  from its games, and candidate 10 was rejected 8 times; trained with the new one on the same
  games, a candidate won 93 of 100 games against generation 9. The other sizes train as before.
  A candidate keeps its parent's weights except for a policy head of another kind.
- From its second attempt on, a candidate's promotion match has twice the games and the threshold,
  by default more than 110 wins of 200, since each further attempt is another chance to be
  promoted by luck. A second or later match that an older version left half played does not go on.

### Added

- `train-generation --policy-head flat|convolutional`, and `policy_head` in `training.json`.
- `python -m go3d_training.bakeoff` compares training recipes on the same games of a generation.

## [0.8.3] - 2026-12-24

### Added

- `training.json` holds `uniform_policy` and `value_baseline`, the losses on the held-out games of
  a network that knows nothing, and the training dashboard shows each generation's policy and value
  gain over them. The policy of size 9 was still almost uniform after nine generations, which the
  losses alone did not show.

### Fixed

- The training dashboard and the docs said that the final loss is measured on held-out games; it is
  the loss on the games trained on.

## [0.8.2] - 2026-12-24

### Fixed

- A queued launch without a spot bid takes the L4 offers it was shown. It could reserve at most
  what its first offer, the cheapest L4, did when it was confirmed, which left out every other L4,
  and the first one too once its price rose, but never the T4. The most is now the reservation of
  the dearest offer shown, and the launch form names it. A launch that is in the queue already
  keeps the amount it was confirmed with.
- A relaunch after a spot reclaim leaves out only the instance type and zone it was reclaimed
  from, not the whole zone: a reclaimed T4 no longer rules out the L4 hosts of its zone.

### Added

- `docs/host-evaluation.md`: how rarely AWS had an L4 in Paris on 2026-12-22 and 23.

## [0.8.1] - 2026-12-23

### Fixed

- `/register/<game id>/` with an empty color answered 500 on the http4s server; it is a 404 now, as
  on the Lambda (#309).
- A request to the http4s server with an `X-Forwarded-For` header of commas only answered 500 on
  every path; the header is ignored now.
- Every response of both servers' routes carries `X-Content-Type-Options: nosniff`, which the ZAP
  scan found missing (#309).

## [0.8.0] - 2026-12-22

The AlphaZero engine trains: milestone 0.8.0 (#12) is complete. Every promoted generation of sizes
5, 7, 9, 11 and 13 beat its predecessor, and the latest plays a full game on the server through
`BotClient`. Since 0.7.0:

- **Engine** (`engine/`): a neural network over ONNX Runtime with a search, self-play, promotion
  matches and test matches; `BotClient --strategy model:<g>` plays a generation, at its komi.
- **Training** (`training/`): training, export and the promotion loop in Python, locally or on
  AWS spot GPU hosts (L4 and T4, by cost per game), which save their state and games in progress
  to the bucket and go on from them after a reclaim.
- **Training dashboard**: launches, queues, relaunches and stops runs, keeps the run and month
  limits, follows their logs, and shows each size's generations with ratings, training metrics,
  test matches and the bot series; a public status page.
- **Docs**: `docs/training-guide.md` for operators, `docs/host-evaluation.md` for the choice of
  hosts.

No change since 0.7.120 but the version.

## [0.7.120] - 2026-12-22

### Added

- `docs/host-evaluation.md`: the cost per promoted generation of every size on the T4 and the L4
  (a generation of size 9 cost a sixth on the L4), and `--parallel` 64 against 32 on the L4: 64
  plays no more games per hour, so 32 stays the default. The recommendations name the L4 for
  every size.

## [0.7.119] - 2026-12-22

### Added

- `docs/training-guide.md`: how to train a board size with the training dashboard, launch,
  queue, follow, relaunch and resume a run, the outcomes, the budget and judging strength, with
  the success signal of 0.8.0 as checked from the published match logs. The README links it.

### Fixed

- The bot series that a cloud host plays with `--bot-series` was lost with the host: its test log
  now goes into the size's state in the bucket with every push, the next host pulls it back, and
  the dashboard's generations panel and charts show its lines with the local ones. A local loop
  never pulls that log over the local test log.
- The launch form's help said the cheapest host is chosen per hour above size 9; it is chosen
  per game for every size since 0.7.118. The reference lists the outcome "exceeded rejections".

## [0.7.118] - 2026-12-21

### Changed

- `cloud-run` and the dashboard choose the host by the cost of a game for every board size, not
  only up to size 9: the L4 for sizes 11 and 13 too, since the games in progress survive a
  reclaim. The spot prices panel lists the offers in that order.
- The first training host of a commit keeps its staged engine in the model bucket
  (`training/engine/<commit>.tar`, expired after 7 days), and the next hosts of the commit take
  it instead of building it, which took 97 s. The host role may write that prefix (Terraform).

## [0.7.117] - 2026-12-21

### Fixed

- `--max-rejections` counts all rejections of the candidate, also those of earlier runs, not
  only the ones in a row of the current run; a run started past the limit plays one attempt.
- The runs list's column of a relaunch chain is "runs", "run 1 of 4", instead of "attempt",
  which read like the attempt of a promotion match.

## [0.7.116] - 2026-12-21

### Changed

- A run gives up after 5 rejections in a row of one promotion by default, not 3, and the launch
  and local forms show the "max rejections" field next to the promotions instead of in the
  folded advanced options.
- A run that gives up after its rejections ends with the outcome "exceeded rejections" in the
  dashboard instead of "failed", also for the runs of earlier loops.

## [0.7.115] - 2026-12-21

### Changed

- `cloud-run` and the dashboard's launches start a host with one instant EC2 Fleet request per
  region and GPU instead of one `run-instances` per offer: AWS launches the offer with the most
  spare capacity at the lowest price, each at its own max price. The ledger records the offer
  that AWS chose. The operator's credentials need `ec2:CreateFleet`, `ec2:CreateLaunchTemplate`
  and `ec2:DeleteLaunchTemplate`.

## [0.7.114] - 2026-12-20

### Added

- The launch form's GPU choices show each GPU's cheapest spot price and best placement score of
  the dashboard's last spot survey.

## [0.7.113] - 2026-12-20

### Added

- The dashboard's launch form can choose the GPU, L4 or T4, instead of the cheapest host, and
  `cloud-run --instance-type` takes a GPU as well as an instance type. The relaunches after a spot
  reclaim keep the choice.

## [0.7.112] - 2026-12-20

### Added

- Self-play and promotion matches save each move when it is played, and `--resume` goes on in the
  middle of a game. A training host that AWS reclaims loses the moves being searched instead of every
  game in play, which at size 13 was up to 7 hours.

## [0.7.111] - 2026-12-20

### Changed

- For sizes up to 9, `cloud-run` and the dashboard's launches and relaunches choose the spot host
  with the lowest cost per game instead of per hour: an L4, which plays 2.9 times as fast as a T4
  for 1.5 times the price, and a T4 if no L4 is free. They try ten offers instead of five.
- An offer over the cost limits gives way to one within them, instead of refusing the run.

## [0.7.110] - 2026-12-20

### Changed

- The training dashboard is built with Svelte 5.61.1 and Vite 8.4.4, and checked with svelte-check
  4.8.1 and typescript-eslint 8.76.0.

## [0.7.109] - 2026-12-20

### Changed

- mypy 2.5.0 checks the types of the training code.

## [0.7.108] - 2026-12-20

### Fixed

- A training host that is stopped also ends processes that the loop started after the stop signal.
- `sbt test` runs the suites one after the other: in parallel, `TestGames` could expire the games
  of another suite, which then failed with a 404.

## [0.7.107] - 2026-12-20

### Added

- `cloud-run --instance-type` launches on that instance type only, to compare GPUs.

## [0.7.106] - 2026-12-20

### Added

- `docs/host-evaluation.md` compares GPUs, providers, WandB and an own machine image for the
  training, by price and by what our own runs cost. It recommends; nothing is switched.

## [0.7.105] - 2026-12-20

### Fixed

- Training and `export-generation` no longer log four "torchvision is not installed" warnings of
  PyTorch's ONNX exporter for each model: they name image operators that the network does not use.

## [0.7.104] - 2026-12-20

### Fixed

- The training dashboard relaunches a reclaimed run for the hours and promotions that its chain
  has left of the first launch, instead of all of them again, and not at all with under half an
  hour or no promotion left; the page says why.
- A relaunch keeps the spot bid that the operator gave the run, instead of 1.2 times the price.

## [0.7.103] - 2026-12-20

### Added

- The self-play report says how much of the slots' time was idle and how long the games ran
  after the last one started (story 22, #265), to show what keeps the GPU below full load.

### Changed

- On the GPU the engine fills each batch up to one of a few sizes (1, 2, 3, 4, 6, 8, 12, 16, 24,
  32, ...), since ONNX Runtime's CUDA convolutions are several times slower when the batch size
  keeps changing among many. Self-play on size 7 took 86 s instead of 163 s on an RTX 4060 with
  four CPU cores; self-play, the promotion matches and the test matches all use it.

## [0.7.102] - 2026-12-19

### Added

- The Generations panel draws per-size charts of the rating, the final loss and the win rate
  against the bots over the generations, and explains the rating scale (Elo, generation 0 at 0)
  and the loss on the page.
- The bot series (`go3d_training/series.py`, story 21): a short test match of a promoted
  generation against each of a fixed set of `SetStrategy` bots, logged to the test log so that
  the rating fit takes it in. The panel offers it for the newest local generation that has not
  played it, and plays it only when the user starts it (`POST /api/series/<size>`), since the
  games load the machine; once the newest generation that played it won 90% of its games against
  every bot, it is not offered any more.
- `promotion-loop --bot-series` plays the series after each promotion, for a cloud host (the
  launch form's other options); a local run started from the dashboard refuses it.

## [0.7.101] - 2026-12-19

### Added

- `training-dashboard` builds its front end (`npm ci` once, then `npm run build`) at its start
  if `training/dashboard/dist` is missing or older than its sources, so `uv run --project
  training training-dashboard` from the checkout's root is all it takes. Without npm or after a
  failed build it still starts and its page says that the front end is not built.
- A run row's tooltip gives when the run started, since when its current step goes and about
  when that ends at the step's pace so far (`stage_started` in the runs API), instead of the
  run id.
- The Test match panel says why a size has no generation to play and how one gets into the
  local store: a local run of the size copies the bucket's, "create generation 0" makes an
  untrained one.

### Fixed

- `OnnxModel.load` on `Device.Cuda` runs the model once on an empty board and falls back to
  the CPU if that fails. The CUDA provider loads cuDNN only when it runs a convolution, so a
  machine without `libcudnn` got a session that failed in its first game
  (`TestSelfPlay.testCudaRunNamesTheDeviceOfTheModel`) instead of the documented fallback.

### Changed

- The dashboard's defaults for `--repository`, `--runs` and `--models` are the checkout's root,
  its `runs/` and its `models/`, whatever directory it is started in. Started in `training/` or
  `training/dashboard`, `..` was not the checkout and sbt failed with a launcher error
  (`ClassCastException ... xsbti.FullReload`) in "create generation 0" of sizes 11 and 13; it
  refuses a directory without `build.sbt` now. Run logs of a dashboard started in `training/`
  are in `training/runs/`: pass `--runs training/runs`, or move them to `runs/`.
- The "Month" panel is "Cloud budget this month" and adds up: what ended runs cost, what runs
  not ended yet hold back (their reservations, the most they may cost), the two together
  against the limit, and what is left. It no longer lists the sum of all reservations, which
  included those of settled runs.
- The loop options other than `--promotions`, and the text for any other option, are folded
  under "advanced options" in the launch and the local form.
- The folds of the page (help texts, advanced options, older generations, test logs, job logs)
  keep the state the operator gave them across the 30 s refreshes, which closed them.
- The Generations panel shows the latest five generations of a size, the older ones folded.
- The runs list shows the two latest chains of each kind and size, also if both failed; it no
  longer adds the latest successful one.

## [0.7.100] - 2026-12-19

### Added

- The plan of a launch shows its deadline next to the reservation: the local time `hours` from
  now if confirmed now, or `hours` after it starts if queued (#288).
- A size and an outcome select in the runs list, which narrow the shown and the archived chains
  by their latest runs, the chains that always show too (`lib/chainfilter.ts`); the choice stays
  across the 30 s polls until the page is reloaded. With no chain left the list says "no run
  matches", and with only archived ones left, how many are archived (#288).

### Changed

- The dashboard's launch and local forms have a number field for each of the loop's options
  `--promotions`, `--max-rejections`, `--selfplay-games`, `--match-games`, `--threshold`,
  `--simulations` and `--parallel`, which shows its default, and an "advanced" text for the other
  options, instead of one text of loop arguments. The defaults and help texts come from the
  loop's parser (`loop_options` in `/api/defaults`). The form sends `--promotions` and the fields
  that differ from their default, then the advanced text; promotions that are not 1 or more, and
  an option that is a field and in the advanced text, are refused on the page (#288).
- The launch panel's help says that a launch of a size goes on from its state
  (`training/state/<size>/`) and its published generations (`<size>/`), as a relaunch does
  (#288).

## [0.7.99] - 2026-12-19

### Changed

- The dashboard's runs list shows, of each kind and size, the 2 latest relaunch chains and, if
  neither is running or done, the latest running or done one; a running or relaunching chain and
  the selected run's always show. The older chains fold away under "archived (n)", closed at
  first, as rows of the same table.

## [0.7.98] - 2026-12-19

### Added

- Sizes 11 and 13 can be started: one list of training sizes, 5, 7, 9, 11 and 13
  (`TRAINING_SIZES` in `common.py`), that `train-generation`, `promotion-loop`, `flip-rate`, the
  engine's commands (`Cli.Sizes`), the dashboard (from `/api/defaults` only, with no fallback
  list), the host role's model prefixes and the status page's cards (the Terraform variable
  `training_sizes`) follow; a test pins the copies outside Python to it. 15 and others are
  refused with the list. They are not trained in 0.8.0 (#263).
- "Create generation 0" on the dashboard's Generations panel, for a size without generation 0 in
  the bucket (`POST /api/generations/<size>/zero`): a job exports it with the contract's defaults
  (6 × 64, komi 4.5, seed 0) and publishes it with `PublishModels`, after which the size launches
  like any other. A size that has one is refused, and a local generation 0 that a failed publish
  left is published by the next try without an export. A plan of a size without generation 0
  names the button (#263).

## [0.7.97] - 2026-12-18

### Added

- The dashboard's launch form has a branch select of the repository's branches on GitHub, master
  first (`GET /api/branches`, asked of GitHub at most every 5 minutes, without a token); a
  refusal of GitHub, such as a used-up rate limit, shows as a short error instead, and master or a
  typed hash still launch. A launch of a branch runs its head; queued, the head as GitHub has it
  when it starts. A typed commit hash overrides the branch and stays pinned.
- A help block in every panel of the dashboard, one line while closed, which explains the panel
  and its controls; the explanations that were inline paragraphs moved into it.

### Changed

- The launch form groups its labelled controls, with their units: what (size, branch, commit),
  how long (hours, relaunches, spot bid) and the loop arguments.
- The runs list shows one row per relaunch chain, its latest run with "attempt n of m" of the
  most its relaunches allow, which expands to the earlier runs. A run's label is its start, size
  and commit (the run id on hover), and the stage text wraps, so the list fits the page.
- The run log is a table of local time, GPU load and wrapped text: an untimed line has the time
  of the line before it (the untimed lines at the start that of the first timed line after
  them), loop and host lines show and raw output is hidden by default, and the kinds and a search
  narrow it down. Its box is about 20 entries high and keeps to the latest one after each refresh
  unless scrolled up.
- The runs list, the run details and the log each collapse to their heading and stay so across
  the refreshes.

## [0.7.96] - 2026-12-18

### Fixed

- A cloud host clones the repository again, up to three times 30 s apart, when a clone fails, as
  on a 503 of GitHub that ended a run in its setup; only the last failure ends the run.

## [0.7.95] - 2026-12-18

### Changed

- The GPU's load is on the loop's lines instead of a line of its own each minute: each line the
  loop writes or passes through has after its time the average since the line before, `gpu
  <utilization>% <used>/<total> MiB`, sampled every 10 s by the loop (`gpu.py`), local runs too;
  no GPU or no sample since the last line, no field. The host's `gpu:` lines are gone, and the
  dashboard reads lines with or without the field.

## [0.7.94] - 2026-12-18

### Changed

- The root project compiles without WartRemover warnings (77 before): loops are folds or
  `@tailrec` functions, default arguments are overloads, constants or required parameters, and
  the state that has to stay mutable (libGDX callbacks, command line options, the thinking time
  limit, `Games.init`) keeps its `var` with a `@SuppressWarnings` that says why. The AWS clients
  are built once per JVM.
- `BotClient --parallel` plays with the parallel strategies; the flag was parsed but not used.

## [0.7.93] - 2026-12-18

### Added

- Timed host logs: every line the promotion loop writes or passes on from its steps starts with
  its UTC time (`2026-12-18T17:00:00Z `), locally and on a cloud host, where the step output now
  passes through the loop; the dashboard reads logs with and without it. A cloud host logs the
  GPU's load once a minute while the loop runs, `gpu: <util> %, <used> of <total> MiB`.
- `promotion-loop --engine <launcher>` runs SelfPlay, Match and PublishModels with `java` on the
  classpath that `sbt engine/stage` staged (`engine/target/universal/stage/bin/go-3d-engine`),
  without sbt. A cloud host builds it once after the pull of the state and passes it to the
  loop, so its log has one sbt build instead of one per step; a relaunch of a commit without
  `--engine` runs sbt in every step as before.
- A local `promotion-loop --bucket` pulls the size's state from `training/state/<size>/` and the
  published generations before its first step, and pushes its state after every step and at its
  end, with a cloud host's rules (published generations left out, `--delete` only after a pull,
  the match logs merged or the run refused before its first step), so a local run goes on from a
  cloud run and the other way round; each sync of a push has 60 s, as on a host. A cloud host
  passes `--host-syncs-state`, so its loop leaves the state to the host. The dashboard starts every
  local run with the model bucket, its profile and region, so they publish promotions too.
- One run per size across local and cloud: the dashboard refuses a local start of a size whose
  cloud run runs and a cloud plan of a size that runs locally, each naming the other run, and
  holds a queued launch or a relaunch of such a size until the local run has ended.
- A public, read-only training status page (`status/index.html` in the new status bucket
  `go3d-status-<random suffix>`, public-read through its bucket policy over S3's HTTPS endpoint,
  Terraform output `status_page_url`): per size the run's state, stage, progress, elapsed time,
  deadline and latest generation with its promotion's wins, and the month's spend against the
  limit; no log, id, region, commit, account or bucket name. Cloud hosts write their size's
  status with every periodic log upload and at their end, the dashboard's watcher that of local
  runs and the month's. A status not updated for 20 minutes shows as stale.

### Changed

- A local run started from the dashboard now needs AWS access: it gets the model bucket, the
  dashboard's profile and the stack's region, and refuses to start if its state cannot be pulled.
  One run per size is enforced by the dashboard only, not by `cloud-run`, a loop started from a
  shell or a dashboard on another machine.

## [0.7.92] - 2026-12-18

### Changed

- Training stops after `--patience` epochs (default 2; 0 trains all of them) without a lower
  held-out loss: on size 9 the held-out loss was lowest after the first of 10 epochs, and the
  other nine took about 1.5 of 1.75 hours. `training.json` keeps `patience`, and `losses` has an
  entry per epoch trained.

## [0.7.91] - 2026-12-18

### Fixed

- Training no longer learns the results of its games by heart. Each epoch trains on a random
  `--sample-share` (default 0.125) of the positions, `--validation-share` (default 0.05) of the
  games is held out and measured after every epoch, and the candidate keeps the weights of the
  epoch with the lowest held-out loss. The size-9 candidates had a value loss of 0.10 to 0.15 on
  their own games and 1.4 to 1.7 on games they had not seen.
- The komi of a candidate moves at most `--komi-step` points (default 1) from its parent's,
  instead of swinging with each refit (4.5, 5.5, 0.5, 2.5 on size 9). `training.json` keeps the
  refitted komi as `refitted_komi`.

## [0.7.90] - 2026-12-18

### Changed

- Spot offers of one price go by AWS's spot placement score of their zone, the best first, in
  `cloud-run` and the dashboard: a reclaim follows capacity, not price, and the tie-break by zone
  name had put every host in one zone. The price still comes first. Each offer's line and the
  dashboard's offer tables show the score; without scores (a failed call) the order is that of
  before, and the plan says so. A relaunch after a spot reclaim leaves out the zone the run was
  reclaimed in, unless it is the only usable one (#277).

## [0.7.89] - 2026-12-18

### Added

- An optional spot bid in USD/h, `cloud-run --max-price` and a field of the dashboard's launch
  form: offers dearer than the bid are left out, and the bid is the reservation's and the
  launch's spot max price instead of the price times `--price-factor`, within the same limits. A
  launch queued with a bid starts at the offers' price then, at or below the bid; a relaunch
  after a spot reclaim drops the bid. Without a bid nothing changes (#272).

## [0.7.88] - 2026-12-18

### Changed

- Training keeps only the two stone planes of each sample, as `uint8`, and builds the five input
  planes a batch at a time: the other three (black to move, moves played, previous pass) follow
  from the move's index and the move before. The planes are bit for bit those of before; on
  size-9 records the loaded records take 0.21 instead of 0.55 GiB.

## [0.7.87] - 2026-12-18

### Added

- The dashboard's Month panel edits the monthly limit: the dashboard writes the SSM parameter
  `/go3d<suffix>/training/month-limit-usd`, which `cloud-run` reads too. It refuses, with the
  reason, a value below the per-run limit or below what the month counts already (#271).

### Changed

- Terraform sets only the first value of the monthly limit (`ignore_changes`), so an apply keeps
  the limit set on the dashboard; `training_month_limit_usd` is that first value (#271).

## [0.7.86] - 2026-12-17

### Changed

- One training host runs per size, not one in all: `cloud-run`, the dashboard's launches and its
  relaunches refuse only a running host of the same size, read from the host's run id (#268).

### Added

- A launch confirmed on the dashboard for a busy size is queued in the model bucket,
  `training/control/queue.json`, where every dashboard lists it and can cancel it. The watcher
  starts the oldest queued launch of a size once its host has ended and its relaunches are done,
  planned again (on master's head as GitHub has it then, if no commit was given) and only if its
  reservation is at most the one confirmed and it still fits the limits (#268).

## [0.7.85] - 2026-12-17

### Fixed

- Training builds its samples in arrays allocated once and drops each record as it is copied,
  instead of concatenating them while every record still holds its planes. That held the samples
  in memory twice and got the training of a size-9 candidate on 600 games killed by the
  out-of-memory killer on a 16 GiB host.

## [0.7.84] - 2026-12-16

### Changed

- The training dashboard keeps each cloud run's state (relaunch allowance, tries, stop request)
  in the model bucket, `training/control/<run id>/state.json`, instead of the checkout's
  `runs/dashboard.json`, which it copies there on start: every dashboard on every checkout sees
  the same runs (#260).
- The ledger is append-only and written conditionally: an append re-reads the ledger and checks
  the limits on what it read, so concurrent launches lose no entry. A failed launch and an ended
  run are settled by a new line instead of a rewrite (#260).
- The month's cost that `cloud-run` and the dashboard check counts an ended run at its settled
  cost (elapsed time at its max price plus overhead), not its full reservation (#260).

### Added

- A relaunch is claimed in the bucket before anything is spent, so two dashboards relaunch a run
  once; a claim its holder did not refresh for 40 minutes is taken over (#260).
- The month panel shows the reserved, settled and remaining figures (#260).

## [0.7.83] - 2026-12-15

### Added

- `CHANGELOG.md`: every PR adds an entry for its version, checked by the `Changelog is updated`
  CI job (#107).

### Changed

- The `Changelog is updated` job accepts any date in the entry's heading, so a PR that is
  reviewed over several days or a "CI Fix" PR without a version bump no longer fails on it.

[0.8.9]: https://github.com/lene/go-3/compare/0.8.8...0.8.9
[0.8.8]: https://github.com/lene/go-3/compare/0.8.7...0.8.8
[0.8.7]: https://github.com/lene/go-3/compare/0.8.6...0.8.7
[0.8.6]: https://github.com/lene/go-3/compare/0.8.5...0.8.6
[0.8.5]: https://github.com/lene/go-3/compare/0.8.4...0.8.5
[0.8.4]: https://github.com/lene/go-3/compare/0.8.3...0.8.4
[0.8.3]: https://github.com/lene/go-3/compare/0.8.2...0.8.3
[0.8.2]: https://github.com/lene/go-3/compare/0.8.1...0.8.2
[0.8.1]: https://github.com/lene/go-3/compare/0.8.0...0.8.1
[0.8.0]: https://github.com/lene/go-3/compare/0.7.120...0.8.0
[0.7.120]: https://github.com/lene/go-3/compare/0.7.119...0.7.120
[0.7.119]: https://github.com/lene/go-3/compare/0.7.118...0.7.119
[0.7.118]: https://github.com/lene/go-3/compare/0.7.117...0.7.118
[0.7.117]: https://github.com/lene/go-3/compare/0.7.116...0.7.117
[0.7.116]: https://github.com/lene/go-3/compare/0.7.115...0.7.116
[0.7.115]: https://github.com/lene/go-3/compare/0.7.114...0.7.115
[0.7.114]: https://github.com/lene/go-3/compare/0.7.113...0.7.114
[0.7.113]: https://github.com/lene/go-3/compare/0.7.112...0.7.113
[0.7.112]: https://github.com/lene/go-3/compare/0.7.111...0.7.112
[0.7.111]: https://github.com/lene/go-3/compare/0.7.110...0.7.111
[0.7.110]: https://github.com/lene/go-3/compare/0.7.109...0.7.110
[0.7.109]: https://github.com/lene/go-3/compare/0.7.108...0.7.109
[0.7.108]: https://github.com/lene/go-3/compare/0.7.107...0.7.108
[0.7.107]: https://github.com/lene/go-3/compare/0.7.106...0.7.107
[0.7.106]: https://github.com/lene/go-3/compare/0.7.105...0.7.106
[0.7.105]: https://github.com/lene/go-3/compare/0.7.104...0.7.105
[0.7.104]: https://github.com/lene/go-3/compare/0.7.103...0.7.104
[0.7.103]: https://github.com/lene/go-3/compare/0.7.102...0.7.103
[0.7.102]: https://github.com/lene/go-3/compare/0.7.101...0.7.102
[0.7.101]: https://github.com/lene/go-3/compare/0.7.100...0.7.101
[0.7.100]: https://github.com/lene/go-3/compare/0.7.99...0.7.100
[0.7.99]: https://github.com/lene/go-3/compare/0.7.98...0.7.99
[0.7.98]: https://github.com/lene/go-3/compare/0.7.97...0.7.98
[0.7.97]: https://github.com/lene/go-3/compare/0.7.96...0.7.97
[0.7.96]: https://github.com/lene/go-3/compare/0.7.95...0.7.96
[0.7.95]: https://github.com/lene/go-3/compare/0.7.94...0.7.95
[0.7.94]: https://github.com/lene/go-3/compare/0.7.93...0.7.94
[0.7.93]: https://github.com/lene/go-3/compare/0.7.92...0.7.93
[0.7.92]: https://github.com/lene/go-3/compare/0.7.91...0.7.92
[0.7.91]: https://github.com/lene/go-3/compare/0.7.90...0.7.91
[0.7.90]: https://github.com/lene/go-3/compare/0.7.89...0.7.90
[0.7.89]: https://github.com/lene/go-3/compare/0.7.88...0.7.89
[0.7.88]: https://github.com/lene/go-3/compare/0.7.87...0.7.88
[0.7.87]: https://github.com/lene/go-3/compare/0.7.86...0.7.87
[0.7.86]: https://github.com/lene/go-3/compare/0.7.85...0.7.86
[0.7.85]: https://github.com/lene/go-3/compare/0.7.84...0.7.85
[0.7.84]: https://github.com/lene/go-3/compare/0.7.83...0.7.84
[0.7.83]: https://github.com/lene/go-3/compare/0.7.80...0.7.83
