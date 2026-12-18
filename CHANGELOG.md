# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). This file starts at
0.7.83; earlier history is in the git log and the
[GitHub releases](https://github.com/lene/go-3/releases).

## [0.7.93] - 2026-12-18

### Changed

- The root project compiles without WartRemover warnings (77 before): loops are folds or
  `@tailrec` functions, default arguments are overloads, constants or required parameters, and
  the state that has to stay mutable (libGDX callbacks, command line options, the thinking time
  limit, `Games.init`) keeps its `var` with a `@SuppressWarnings` that says why. The AWS clients
  are built once per JVM.
- `BotClient --parallel` plays with the parallel strategies; the flag was parsed but not used.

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
