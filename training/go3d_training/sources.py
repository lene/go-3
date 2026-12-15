"""Where the training dashboard reads its runs: the model bucket, the hosts and this machine.

`RunSources` builds the runs of `runs.py` from the ledger and the host logs in the bucket, the
state of the hosts, and the run logs of `runs/` with the state of their processes. Listings of
the bucket are read again at most every `CACHE_SECONDS`, objects only when their ETag changes,
the hosts of a region at most every `CACHE_SECONDS`, and a log is summarized again only when it
changed.
"""

import json
import os
import re
import signal
import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from go3d_training import cloud, loop, runs
from go3d_training.store import match_log_path

# what the page polls is read from the bucket at most this often
CACHE_SECONDS = 30
# a host is looked up until this long after its deadline; its schedule has terminated it then
HOST_LOOKUP_MARGIN = cloud.TERMINATE_GRACE + timedelta(minutes=10)
RUN_ID = re.compile(r"[0-9A-Za-z-]{1,80}")
# a cloud host mirrors its store there, the generations that are not published yet among them
STATE_PREFIX = "training/state"


def state_match_log_key(size: int) -> str:
    """The key of a size's match log in the cloud state of the bucket."""
    return f"{STATE_PREFIX}/{size}/models/{match_log_path(Path(), size).name}"


class DashboardError(Exception):
    """A request that the dashboard refuses, with the text that the page shows."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(at: datetime) -> str:
    return at.strftime(loop.LOG_TIME)


def parse_iso(text: str) -> datetime:
    return datetime.strptime(text, loop.LOG_TIME).replace(tzinfo=UTC)


class TtlCache[T]:
    """Values that are fetched again once they are older than `seconds`."""

    def __init__(self, clock: cloud.Clock, seconds: float) -> None:
        self.clock = clock
        self.seconds = seconds
        self.values: dict[str, tuple[datetime, T]] = {}
        self.lock = threading.Lock()
        # a lock per key: a slow fetch holds up only the requests for its own key
        self.locks: dict[str, threading.Lock] = {}

    def get(self, key: str, fetch: Callable[[], T]) -> T:
        with self.lock:
            key_lock = self.locks.setdefault(key, threading.Lock())
        with key_lock:
            now = self.clock()
            cached = self.values.get(key)
            if cached is not None and (now - cached[0]).total_seconds() < self.seconds:
                return cached[1]
            value = fetch()
            self.values[key] = (now, value)
            return value


@dataclass(frozen=True)
class Listed:
    """An object of a bucket listing: its ETag and when it was last written."""

    etag: str
    modified: datetime | None


def _listed(entry: dict[str, Any]) -> Listed:
    try:
        modified: datetime | None = datetime.fromisoformat(entry["LastModified"])
    except (KeyError, TypeError, ValueError):
        modified = None
    return Listed(str(entry.get("ETag", "")), modified)


class Bucket:
    """The model bucket as the dashboard reads it: listings cached for `CACHE_SECONDS`, objects
    read again only when their ETag changes."""

    def __init__(self, aws: cloud.Aws, name: str, region: str, clock: cloud.Clock) -> None:
        self.aws = aws
        self.name = name
        self.region = region
        self.listings: TtlCache[dict[str, Listed]] = TtlCache(clock, CACHE_SECONDS)
        self.objects: dict[str, tuple[str, str]] = {}
        self.lock = threading.Lock()

    def listing(self, prefix: str) -> dict[str, Listed]:
        """The objects under `prefix`."""
        return self.listings.get(prefix, lambda: self._list(prefix))

    def _list(self, prefix: str) -> dict[str, Listed]:
        args = ("--bucket", self.name, "--prefix", prefix)
        answer = cloud.call(self.aws, self.region, "s3api", "list-objects-v2", *args)
        return {entry["Key"]: _listed(entry) for entry in answer.get("Contents", [])}

    def _listed(self, key: str) -> Listed | None:
        return self.listing(key.rsplit("/", 1)[0] + "/").get(key)

    def modified(self, key: str) -> datetime | None:
        """When the object at `key` was last written, None if there is none."""
        listed = self._listed(key)
        return listed.modified if listed is not None else None

    def read(self, key: str, listing: dict[str, Listed] | None = None) -> str | None:
        """The object at `key`, None if there is none; looked up in `listing` if given, a listing
        that holds the key's prefix, which saves a listing of the key's own prefix."""
        listed = listing.get(key) if listing is not None else self._listed(key)
        if listed is None:
            return None
        etag = listed.etag
        with self.lock:
            cached = self.objects.get(key)
            if cached is not None and cached[0] == etag:
                return cached[1]
        text = self.aws(["s3", "cp", f"s3://{self.name}/{key}", "-", "--region", self.region], None)
        with self.lock:
            self.objects[key] = (etag, text)
        return text


class Settings:
    """What the dashboard keeps of its own, per run, in a JSON file: the relaunches allowed and
    used, the relaunch tries, and when a stop was requested."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.values: dict[str, dict[str, Any]] = (
            json.loads(path.read_text()) if path.is_file() else {}
        )

    def get(self, run_id: str) -> dict[str, Any]:
        with self.lock:
            return dict(self.values.get(run_id, {}))

    def update(self, run_id: str, **changes: Any) -> dict[str, Any]:
        with self.lock:
            values = {**self.values.get(run_id, {}), **changes}
            self.values[run_id] = values
            self.path.parent.mkdir(parents=True, exist_ok=True)
            staged = self.path.with_name(f".{self.path.name}.tmp")
            staged.write_text(json.dumps(self.values, indent=2, sort_keys=True))
            staged.replace(self.path)
            return dict(values)


def _proc_state(pid: int) -> tuple[str, bytes] | None:
    """The state letter and the command line of a process from /proc, None if it has none."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return stat.rsplit(")", 1)[1].split()[0], cmdline


class LocalProcesses:
    """The loops on this machine: started in a session of their own, stopped with TERM to it."""

    LOOP_NAMES = (b"promotion-loop", b"go3d_training.loop")

    def __init__(self) -> None:
        self.started: dict[int, subprocess.Popen[bytes]] = {}
        self.lock = threading.Lock()

    def start(self, args: Sequence[str], cwd: Path, log: Path) -> int:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as output:
            process = subprocess.Popen(
                list(args),
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        with self.lock:
            self.started[process.pid] = process
        return process.pid

    def alive(self, pid: int) -> bool:
        """Whether `pid` is a loop that still runs; a loop this process started is reaped."""
        with self.lock:
            process = self.started.get(pid)
        if process is not None:
            return process.poll() is None
        if not Path("/proc").is_dir():
            try:
                os.kill(pid, 0)
            except OSError:
                return False
            return True
        state = _proc_state(pid)
        if state is None or state[0] == "Z":
            return False
        return any(name in state[1] for name in self.LOOP_NAMES)

    def terminate(self, pid: int) -> None:
        """TERM to the loop's process group, its steps included; to the loop alone if the group
        is that of the dashboard."""
        group = os.getpgid(pid)
        if group != os.getpgrp():
            os.killpg(group, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)


class RunSources:
    """The runs of the ledger and of `runs/`, from the sources that write them."""

    def __init__(
        self,
        stack: cloud.RunOptions,
        runs_dir: Path,
        aws: cloud.Aws,
        clock: cloud.Clock,
        processes: LocalProcesses,
    ) -> None:
        self.stack = stack
        self.runs_dir = runs_dir
        self.aws = aws
        self.clock = clock
        self.processes = processes
        self.hosts: TtlCache[list[cloud.Host]] = TtlCache(clock, CACHE_SECONDS)
        self.summaries: dict[str, tuple[str, runs.LogSummary]] = {}
        self.lock = threading.Lock()
        self._bucket: Bucket | None = None

    def bucket(self) -> Bucket:
        with self.lock:
            if self._bucket is None:
                stack = self.stack
                name = cloud.model_bucket(cloud.account_id(self.aws, stack), stack)
                self._bucket = Bucket(self.aws, name, stack.stack_region, self.clock)
            return self._bucket

    def _summary(self, key: str, text: str) -> runs.LogSummary:
        """The summary of a log, made again only when the log changed."""
        with self.lock:
            cached = self.summaries.get(key)
            if cached is not None and cached[0] == text:
                return cached[1]
        summary = runs.summarize(text)
        with self.lock:
            self.summaries[key] = (text, summary)
        return summary

    def host(self, region: str, run_id: str) -> cloud.Host | None:
        """The host of a run that is not terminated, None if there is none."""
        found = self.hosts.get(region, lambda: cloud.active_hosts(self.aws, region))
        return next((host for host in found if host.run_id == run_id), None)

    def _ledger_entries(self) -> list[dict[str, Any]]:
        bucket = self.bucket()
        keys = sorted(bucket.listing(f"{cloud.LEDGER_PREFIX}/"))
        return runs.ledger_entries(text for key in keys if (text := bucket.read(key)))

    def cloud_runs(self) -> list[tuple[runs.Run, dict[str, Any]]]:
        """The cloud runs of the ledger, with their entries."""
        now = self.clock()
        bucket = self.bucket()
        found = []
        for entry in self._ledger_entries():
            run_id = entry["run_id"]
            key = cloud.log_key(run_id)
            text = bucket.read(key)
            summary = self._summary(key, text) if text is not None else None
            log = runs.HostLog(summary, bucket.modified(key)) if summary is not None else None
            state, instance = None, None
            deadline = runs.launched_at(entry) + timedelta(hours=runs.requested_hours(entry))
            if summary is None or summary.host_end is None:
                if now <= deadline + HOST_LOOKUP_MARGIN and entry.get("region"):
                    try:
                        host = self.host(entry["region"], run_id)
                    except cloud.CloudError:
                        # one region's failed lookup leaves the other runs to show
                        host, state = None, runs.UNKNOWN_HOST
                    else:
                        state = host.state if host else "terminated"
                    instance = host.instance_id if host else None
                else:
                    state = "terminated"
            found.append((runs.cloud_run(entry, log, state, now, instance), entry))
        return found

    def local_runs(self) -> list[runs.Run]:
        now = self.clock()
        found = []
        for path in sorted(self.runs_dir.glob(f"*{loop.LOG_SUFFIX}")):
            summary = self._summary(str(path), path.read_text(errors="replace"))
            alive = summary.pid is not None and self.processes.alive(summary.pid)
            modified = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            found.append(runs.local_run(path.stem, summary, alive, modified, now))
        return found

    def find(self, run_id: str) -> tuple[runs.Run, dict[str, Any] | None]:
        if not RUN_ID.fullmatch(run_id):
            raise DashboardError(f"{run_id} is not a run id")
        local = self.runs_dir / f"{run_id}{loop.LOG_SUFFIX}"
        if local.is_file():
            return next(run for run in self.local_runs() if run.run_id == run_id), None
        for run, entry in self.cloud_runs():
            if run.run_id == run_id:
                return run, entry
        raise DashboardError(f"no run {run_id}")
