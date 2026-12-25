"""Where the training dashboard reads its runs: the model bucket, the hosts and this machine.

`RunSources` builds the runs of `runs.py` from the ledger and the host logs in the bucket, the
state of the hosts, and the run logs of `runs/` with the state of their processes. `RunStates`
keeps what the dashboards know of each cloud run in the bucket, where every dashboard on every
checkout sees it, and `LaunchQueue` the launches that wait there for their size's host.
Listings of the bucket are read again at most every `CACHE_SECONDS`, objects only when their
ETag changes, the hosts of a region at most every `CACHE_SECONDS`, and a log is summarized
again only when it changed.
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

from go3d_training import cloud, loop, processes, runs
from go3d_training.store import match_log_path, test_log_path

# what the page polls is read from the bucket at most this often
CACHE_SECONDS = 30
RUN_ID = re.compile(r"[0-9A-Za-z-]{1,80}")
# a cloud host mirrors its store there, the generations that are not published yet among them
STATE_PREFIX = "training/state"


def state_match_log_key(size: int) -> str:
    """The key of a size's match log in the cloud state of the bucket."""
    return f"{STATE_PREFIX}/{size}/models/{match_log_path(Path(), size).name}"


def state_test_log_key(size: int) -> str:
    """The key of a size's test log in the cloud state of the bucket: a host's bot series."""
    return f"{STATE_PREFIX}/{size}/models/{test_log_path(Path(), size).name}"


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

    def forget(self, stale: Callable[[str], bool]) -> None:
        """Fetch the values of the keys that are `stale` again on their next `get`."""
        with self.lock:
            for key in [key for key in self.values if stale(key)]:
                del self.values[key]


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

    def wrote(self, key: str, written: cloud.Rewritten) -> None:
        """Take note of an object that this process wrote: the listings that hold it are read
        again, and the object is not, as long as no one else writes it."""
        if written.etag is None:
            return
        with self.lock:
            self.objects[key] = (written.etag, written.text)
        self.changed(key)

    def changed(self, key: str) -> None:
        """Take note of an object that may have been written: the listings that hold it are read
        again."""
        self.listings.forget(key.startswith)


def _state(text: str, key: str) -> dict[str, Any]:
    try:
        values = json.loads(text) if text else {}
    except ValueError:
        values = None
    if not isinstance(values, dict):
        raise cloud.CloudError(f"{key} in the model bucket is not a JSON object: fix it by hand")
    return values


def _state_text(values: dict[str, Any]) -> str:
    return json.dumps(values, indent=2, sort_keys=True) + "\n"


def _created(text: str) -> Callable[[str], str | None]:
    """The change of `cloud.rewrite` that writes `text` only where there is nothing yet."""
    return lambda found: None if found else text


class RunStates:
    """What the dashboards keep of each cloud run, in `training/control/<run id>/state.json` of
    the model bucket: the relaunches allowed and used, the relaunch tries, and when a stop was
    requested. The listing of `training/control/` is read at most every `CACHE_SECONDS`, a
    state only when its ETag changed; an update writes through, conditional on the state it
    changed, so that two dashboards that change one run at once lose neither change."""

    def __init__(self, bucket: Callable[[], Bucket]) -> None:
        self.bucket = bucket

    def get(self, run_id: str) -> dict[str, Any]:
        bucket = self.bucket()
        key = cloud.state_key(run_id)
        text = bucket.read(key, bucket.listing(f"{cloud.CONTROL_PREFIX}/"))
        return _state(text or "", key)

    def update(self, run_id: str, **changes: Any) -> dict[str, Any]:
        return self.change(run_id, lambda state: changes)

    def change(
        self, run_id: str, changes: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> dict[str, Any]:
        """Merge `changes` of the run's state as it is in the bucket into it, and return the
        state written; `changes` sees the state again if another dashboard wrote in between."""
        bucket = self.bucket()
        key = cloud.state_key(run_id)

        def change(text: str) -> str:
            state = _state(text, key)
            return _state_text({**state, **changes(state)})

        written = cloud.rewrite(bucket.aws, bucket.name, bucket.region, key, change)
        bucket.wrote(key, written)
        return _state(written.text, key)

    def migrate(self, values: dict[str, dict[str, Any]]) -> list[str]:
        """Copy the state of each cloud run of `values`, a dashboard's settings file, that has
        no state in the bucket yet; the run ids copied."""
        bucket = self.bucket()
        listing = bucket.listing(f"{cloud.CONTROL_PREFIX}/")
        copied = []
        for run_id, state in sorted(values.items()):
            key = cloud.state_key(run_id)
            if not RUN_ID.fullmatch(run_id) or runs.is_local(run_id) or key in listing:
                continue
            created = _created(_state_text(state))
            written = cloud.rewrite(bucket.aws, bucket.name, bucket.region, key, created)
            bucket.wrote(key, written)
            if written.etag is not None:
                copied.append(run_id)
        return copied


def _queue(text: str, key: str) -> dict[str, Any]:
    """The queue of `text`: its entries, and when a queued launch of each size last started."""
    queue = _state(text, key)
    entries, started = queue.get("entries", []), queue.get("started", {})
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise cloud.CloudError(f"{key} in the model bucket has no list of entries: fix it by hand")
    if not isinstance(started, dict) or not all(_is_time(at) for at in started.values()):
        raise cloud.CloudError(f"{key} in the model bucket has no starts by size: fix it by hand")
    return {"entries": entries, "started": started}


def _is_time(value: Any) -> bool:
    try:
        parse_iso(value)
    except (TypeError, ValueError):
        return False
    return True


class LaunchQueue:
    """The launches that the dashboards queued for a size whose host runs, oldest first, in
    `training/control/queue.json` of the model bucket, where every dashboard sees them. It is
    read like a run state (`RunStates`), and every write is conditional on the queue it changed:
    an entry leaves it once, so that of two dashboards only one starts or cancels it. The queue
    also keeps when a queued launch of each size last started, which holds up the next one of
    that size for a while (`take`), until the host of the first shows in the host listings."""

    def __init__(self, bucket: Callable[[], Bucket]) -> None:
        self.bucket = bucket

    def entries(self) -> list[dict[str, Any]]:
        return list(self.read()["entries"])

    def started(self) -> dict[str, str]:
        """When a queued launch of each size last started, by size."""
        return dict(self.read()["started"])

    def read(self) -> dict[str, Any]:
        """The queue: its `entries`, and when a queued launch of each size `started`."""
        bucket = self.bucket()
        key = cloud.queue_key()
        return _queue(bucket.read(key, bucket.listing(f"{cloud.CONTROL_PREFIX}/")) or "", key)

    def add(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Queue `entry` behind the others."""
        self._change(lambda queue: {**queue, "entries": [*queue["entries"], entry]})
        return entry

    def remove(self, queue_id: str) -> dict[str, Any] | None:
        """Take the entry `queue_id` out of the queue, None if it is not queued (any more)."""
        return self._leave(queue_id, lambda queue, entry: queue)

    def take(self, queue_id: str, now: datetime, guard: timedelta) -> dict[str, Any] | None:
        """Take the entry `queue_id` out of the queue to start it, if it is the oldest of its
        size and no queued launch of its size started within `guard`; None otherwise, also if
        another dashboard took it. The start is recorded in the same write."""

        def started(queue: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any] | None:
            size = str(entry.get("size"))
            head = next(e for e in queue["entries"] if str(e.get("size")) == size)
            last = queue["started"].get(size)
            if head is not entry or (last is not None and now < parse_iso(last) + guard):
                return None
            return {**queue, "started": {**queue["started"], size: iso(now)}}

        return self._leave(queue_id, started)

    def _leave(
        self,
        queue_id: str,
        then: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        """Remove the entry `queue_id` and apply `then` to the queue and the entry; nothing is
        written if there is no such entry or `then` gives None."""
        left: list[dict[str, Any]] = []

        def change(queue: dict[str, Any]) -> dict[str, Any] | None:
            left.clear()
            entry = next((e for e in queue["entries"] if e.get("queue_id") == queue_id), None)
            changed = then(queue, entry) if entry is not None else None
            if entry is None or changed is None:
                return None
            left.append(entry)
            return {**changed, "entries": [e for e in queue["entries"] if e is not entry]}

        written = self._change(change)
        return left[0] if written.etag is not None and left else None

    def _change(self, change: Callable[[dict[str, Any]], dict[str, Any] | None]) -> cloud.Rewritten:
        bucket = self.bucket()
        key = cloud.queue_key()

        def rewrite(text: str) -> str | None:
            changed = change(_queue(text, key))
            return _state_text(changed) if changed is not None else None

        written = cloud.rewrite(bucket.aws, bucket.name, bucket.region, key, rewrite)
        bucket.wrote(key, written)
        return written


class Settings:
    """What the dashboard keeps of its own local runs, per run, in a JSON file of the runs
    directory: when a stop was requested. Before the state of the cloud runs moved to the
    bucket (`RunStates`), it held theirs too, which `RunStates.migrate` copies from it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.values: dict[str, dict[str, Any]] = (
            json.loads(path.read_text()) if path.is_file() else {}
        )

    def get(self, run_id: str) -> dict[str, Any]:
        with self.lock:
            return dict(self.values.get(run_id, {}))

    def get_all(self) -> dict[str, dict[str, Any]]:
        with self.lock:
            return {run_id: dict(values) for run_id, values in self.values.items()}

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

    def start(
        self, args: Sequence[str], cwd: Path, log: Path, environment: dict[str, str] | None = None
    ) -> int:
        """Start a loop with `environment` on top of this process's own."""
        process = processes.spawn_to_log(args, cwd, log, environment)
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
            state, instance, shown = None, None, entry
            deadline = runs.launched_at(entry) + timedelta(hours=runs.requested_hours(entry))
            # a group may have started a new host after one that was interrupted
            ended = runs.is_over if entry.get("group") else runs.has_ended
            if summary is None or not ended(summary):
                if now <= deadline + runs.HOST_LOOKUP_MARGIN and entry.get("region"):
                    try:
                        host = self.host(entry["region"], run_id)
                    except cloud.CloudError:
                        # one region's failed lookup leaves the other runs to show
                        host, state = None, runs.UNKNOWN_HOST
                    else:
                        state = host.state if host else "terminated"
                    instance = host.instance_id if host else None
                    if host and entry.get("group"):
                        # which type AWS took, the ledger cannot say
                        shown = {**entry, "instance_type": host.instance_type}
                else:
                    state = "terminated"
            found.append((runs.cloud_run(shown, log, state, now, instance), entry))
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
