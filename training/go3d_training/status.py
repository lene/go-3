"""The public training status: `status/<size>.json` and `status/month.json` in the status bucket.

The page `status/index.html` of that bucket (`infra/terraform/go3d-readonly/status/index.html`,
uploaded by Terraform) renders them for anyone with its URL. A cloud host writes its size's
status with every periodic upload of its log and at its end (`cloud_bootstrap.sh`, through
`python -m go3d_training.status host`), the training dashboard's watcher that of a size whose
latest run is local, and the month's (`StatusWriter`). This module imports nothing that loads
PyTorch, since the host runs it every few minutes. A status holds the run's state, stage,
progress, start, elapsed time and deadline, and the size's latest generation with its
promotion's wins; never a log line, a run or instance id, a region, a commit, an account or a
bucket name.
"""

import argparse
import json
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeGuard

from go3d_training import cloud, runs
from go3d_training.common import LOG_TIME, TRAINING_SIZES

STATUS_PREFIX = "status"
MONTH_KEY = f"{STATUS_PREFIX}/month.json"
CONTENT_TYPE = "application/json"
# a browser asks again for every load, so the page shows the latest upload
CACHE_CONTROL = "no-cache"
# a status that did not change is written again after this long, so its `updated` stays recent
REFRESH_SECONDS = 600
# the stage of a run as the page shows it: a publish without the bucket it publishes to
PUBLIC_STAGE = re.compile(
    r"(self-play of generation \d+, batch \d+|training of candidate \d+"
    r"|match of candidate \d+, attempt \d+|publish of generation \d+"
    r"|test match of candidate \d+-\d+ against generation \d+)( to \S+)?"
)
# the state of a host before its loop's first line
SETTING_UP = "setting up"


def status_key(size: int) -> str:
    return f"{STATUS_PREFIX}/{size}.json"


def _iso(at: datetime | None) -> str | None:
    return at.strftime(LOG_TIME) if at is not None else None


def public_stage(stage: str | None) -> str | None:
    """The stage of a run without what the page must not show, None if it is no known stage."""
    match = PUBLIC_STAGE.fullmatch(stage or "")
    return match.group(1) if match else None


def latest_promotion(match_log: str) -> dict[str, int] | None:
    """The latest promotion of a match log: its generation, the candidate's wins and the games."""
    latest = None
    for text in match_log.splitlines():
        try:
            line = json.loads(text)
        except ValueError:
            continue
        if not isinstance(line, dict) or line.get("promoted") is not True:
            continue
        fields = ("generation", "candidate_wins", "games")
        counts = [value for key in fields if _count(value := line.get(key))]
        if len(counts) == len(fields):
            generation, wins, games = counts
            latest = {"generation": generation, "wins": wins, "games": games}
    return latest


def _count(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class RunStatus:
    """What the page shows of a size's run."""

    state: str
    stage: str | None
    progress: runs.Progress | None
    started: datetime | None
    elapsed_seconds: float | None
    deadline: datetime | None = None


def size_status(size: int, run: RunStatus, match_log: str, now: datetime) -> dict[str, Any]:
    """The status of `size` as `status/<size>.json` holds it."""
    promotion = latest_promotion(match_log)
    progress = run.progress
    return {
        "size": size,
        "updated": _iso(now),
        "state": run.state,
        "stage": public_stage(run.stage),
        "progress": None if progress is None else vars(progress),
        "started": _iso(run.started),
        "elapsed_seconds": None if run.elapsed_seconds is None else round(run.elapsed_seconds),
        "deadline": _iso(run.deadline),
        "latest_generation": 0 if promotion is None else promotion["generation"],
        "promotion": None
        if promotion is None
        else {"wins": promotion["wins"], "games": promotion["games"]},
    }


def run_status(run: runs.Run) -> RunStatus:
    """The status of a run of the dashboard."""
    return RunStatus(
        run.outcome, run.stage, run.progress, run.started, run.elapsed_seconds, run.deadline
    )


def host_status(log: str, started: datetime, deadline: datetime, now: datetime) -> RunStatus:
    """The status of a host from its log, as it writes it while it runs and at its end."""
    summary = runs.summarize(log)
    ended = runs.host_outcome(summary, deadline, now)
    if ended is not None:
        state = ended
    elif summary.pid is not None or summary.stage is not None:
        state = runs.RUNNING
    else:
        state = SETTING_UP
    end = summary.last_time if ended is not None and summary.last_time else now
    elapsed = max((end - started).total_seconds(), 0.0)
    return RunStatus(state, summary.stage, summary.progress, started, elapsed, deadline)


def month_status(cost: cloud.MonthCost, limits: cloud.Limits, now: datetime) -> dict[str, Any]:
    """The month as `status/month.json` holds it: what it counts against the limit."""
    return {
        "month": f"{now:%Y-%m}",
        "counted_usd": round(cost.usd, 2),
        "limit_usd": limits.month_usd,
        "as_of": _iso(now),
    }


def status_text(status: dict[str, Any]) -> str:
    return json.dumps(status, indent=2) + "\n"


class StatusWriter:
    """Writes the status objects to the status bucket that `bucket` names (None: none), each
    only when it changed, apart from its time, or `REFRESH_SECONDS` after it was last written."""

    TIME_FIELDS = ("updated", "as_of")

    def __init__(
        self,
        aws: cloud.Aws,
        bucket: Callable[[], str | None],
        region: str,
        clock: cloud.Clock,
    ) -> None:
        self.aws = aws
        self.bucket = bucket
        self.region = region
        self.clock = clock
        self.written: dict[str, tuple[dict[str, Any], datetime]] = {}

    def write(self, key: str, status: dict[str, Any]) -> bool:
        """Write `status` to `key` if it is due; whether it was written."""
        name = self.bucket()
        if name is None:
            return False
        now = self.clock()
        content = {field: value for field, value in status.items() if field not in self.TIME_FIELDS}
        last = self.written.get(key)
        if last is not None and last[0] == content:
            if (now - last[1]).total_seconds() < REFRESH_SECONDS:
                return False
        target = f"s3://{name}/{key}"
        args = ["s3", "cp", "-", target, "--content-type", CONTENT_TYPE]
        self.aws(
            [*args, "--cache-control", CACHE_CONTROL, "--region", self.region], status_text(status)
        )
        self.written[key] = (content, now)
        return True


def latest_local_runs(found: Sequence[runs.Run]) -> dict[int, runs.Run]:
    """The sizes whose latest run, of all runs local and cloud, is local: its status is the
    dashboard's to write; a cloud host writes that of its own."""
    latest: dict[int, runs.Run] = {}
    for run in runs.newest_first(found):
        if run.size is not None and run.size not in latest:
            latest[run.size] = run
    return {size: run for size, run in latest.items() if run.kind == runs.LOCAL}


def _epoch(text: str) -> datetime:
    return datetime.fromtimestamp(int(text), UTC)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="go3d_training.status", description="Print the public status of a training host."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    host = commands.add_parser("host", help="the status of a host from its log")
    host.add_argument("--size", type=int, required=True, choices=TRAINING_SIZES)
    host.add_argument("--log", type=Path, required=True, help="the host's log")
    host.add_argument("--match-log", type=Path, required=True, help="the size's match log")
    host.add_argument("--started", type=_epoch, required=True, help="seconds since the epoch")
    host.add_argument("--deadline", type=_epoch, required=True, help="seconds since the epoch")
    return parser


def main(argv: Sequence[str] | None = None, clock: cloud.Clock | None = None) -> None:
    args = _parser().parse_args(argv)
    now = (clock or (lambda: datetime.now(UTC)))()
    log = args.log.read_text(errors="replace") if args.log.is_file() else ""
    match_log = args.match_log.read_text() if args.match_log.is_file() else ""
    run = host_status(log, args.started, args.deadline, now)
    sys.stdout.write(status_text(size_status(args.size, run, match_log, now)))


if __name__ == "__main__":
    main()
