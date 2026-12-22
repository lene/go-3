"""The state of a size in the model bucket, pulled and pushed by a loop on this machine.

A cloud host keeps the loop's unpublished state (self-play records, candidates, rejected
candidates, a generation promoted but not published yet, the match log, the test log of its bot
series) in
`s3://<bucket>/training/state/<size>/` (`cloud_bootstrap.sh`, `pull_state` and `push_state`).
A local loop with `--bucket` does the same, with the host's layout and rules, so that a local
run goes on from a cloud run of its size and the other way round:

- the pull fetches the published match log (`<size>/matches.jsonl`) and that of the state first,
  and fails before anything is written to the store if neither the local one, the published one
  nor the state's continues the others: the match log only grows, so the longest is the latest
  if every other is its start. Then it syncs the published generations (`<size>/<g>/`) into the
  store, the state's records and store over the local ones but the test log (a host's bot series,
  which the dashboard reads from the state), and keeps the longest match log. A
  sync that fails ends the pull, after what the syncs before it wrote: the match log is written
  last, and a rerun pulls again;
- the push mirrors the store's unpublished part (`[0-9]*/`, `candidates/`, `rejected/` and the
  match log, without the generations that the pull found published) and the records to the
  state, deleting there what the loop moved away, and never before a pull: a push with
  `--delete` before it would empty the state. Hidden files and directories are partial, a record
  being written or training's staging directory, and stay out. A push that fails or takes more
  than `PUSH_SECONDS` per sync is reported, and the next one catches up.

All calls go through the AWS CLI, with the credentials and region of its environment.
"""

import json
import shlex
import subprocess  # nosec B404: the loop's own AWS CLI command, never a page's text
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

STATE_PREFIX = "training/state"
MATCH_LOG = "matches.jsonl"
# the test log: a host's in the state is never pulled over this machine's, nor pushed over it
TEST_LOG = "tests.jsonl"
# a candidate's record of the games of its match that finished (go3d.engine.MatchProgress)
PROGRESS_FILE = "match-progress.jsonl"
QUIET = "--only-show-errors"
HIDDEN = ("--exclude", ".*", "--exclude", "*/.*")
GENERATIONS = "[0-9]*/*"
# the store's part that a push mirrors: generations, candidates, rejected ones, the match log
STORE_PARTS = (GENERATIONS, "candidates/*", "rejected/*", MATCH_LOG)

# the time limit of one sync of a push, as the host's (cloud_bootstrap.sh), so that a hung one
# leaves the loop going; the next push catches up
PUSH_SECONDS = 60


class Aws(Protocol):
    """Runs `aws <args>`, within `timeout` seconds if given, and returns its output, or raises a
    StateError."""

    def __call__(self, args: Sequence[str], timeout: float | None = None) -> str: ...


Say = Callable[[str], None]


class StateError(Exception):
    """A pull that cannot go on: an AWS call failed, or the match logs do not continue each
    other."""


def aws_command(command: str) -> Aws:
    """The AWS CLI `command` (e.g. `aws --profile p`), as an Aws."""
    prefix = shlex.split(command)

    def run(args: Sequence[str], timeout: float | None = None) -> str:
        try:
            result = subprocess.run(  # nosec B603: no shell, and the loop builds the arguments
                [*prefix, *args], capture_output=True, text=True, check=False, timeout=timeout
            )
        except subprocess.TimeoutExpired as error:
            raise StateError(f"aws {' '.join(args[:2])} timed out after {timeout:g} s") from error
        except OSError as error:
            raise StateError(f"the AWS CLI could not start: {error}") from error
        if result.returncode != 0:
            raise StateError(f"aws {' '.join(args[:2])}: {result.stderr.strip()}")
        return result.stdout

    return run


def latest_match_log(logs: dict[str, str | None]) -> str | None:
    """The latest of the match logs by name, None if there is none: the longest, if every other
    is its start; else a StateError naming the logs that diverge."""
    present = {name: text for name, text in logs.items() if text is not None}
    if not present:
        return None
    longest = max(present.values(), key=len)
    diverged = sorted(name for name, text in present.items() if not longest.startswith(text))
    if diverged:
        names = ", ".join(sorted(present))
        raise StateError(
            f"the match logs ({names}) differ: {', '.join(diverged)} does not continue the others"
        )
    return longest


def published_generations(listing: str) -> list[int]:
    """The generations of an `s3api list-objects-v2 --delimiter /` answer of a size's prefix."""
    try:
        answer = json.loads(listing) if listing.strip() else {}
    except ValueError as error:
        raise StateError(
            f"the listing of the published generations is not JSON: {error}"
        ) from error
    if not isinstance(answer, dict):
        raise StateError(f"the listing of the published generations is not an object: {listing}")
    prefixes = answer.get("CommonPrefixes") or []
    names = [str(entry.get("Prefix", "")).rstrip("/").rsplit("/", 1)[-1] for entry in prefixes]
    return sorted(int(name) for name in names if name.isdigit())


@dataclass
class StateSync:
    """The pull and push of the state of `size` between the bucket and the local store and
    records (their roots, as the loop's `--models` and `--records`)."""

    aws: Aws
    bucket: str
    size: int
    models: Path
    records: Path
    pulled: bool = False
    published: list[int] = field(default_factory=list)
    push_seconds: float = PUSH_SECONDS

    @property
    def state_uri(self) -> str:
        return f"s3://{self.bucket}/{STATE_PREFIX}/{self.size}"

    @property
    def published_uri(self) -> str:
        return f"s3://{self.bucket}/{self.size}"

    @property
    def store(self) -> Path:
        return self.models / str(self.size)

    @property
    def size_records(self) -> Path:
        return self.records / str(self.size)

    def pull(self, say: Say) -> None:
        """The published generations and the state into the store and the records; nothing is
        written if the match logs diverge or a call fails before."""
        published = published_generations(
            self.aws(
                [
                    *("s3api", "list-objects-v2", "--bucket", self.bucket),
                    *("--prefix", f"{self.size}/", "--delimiter", "/", "--output", "json"),
                ]
            )
        )
        local_log = self.store / MATCH_LOG
        with tempfile.TemporaryDirectory() as scratch:
            logs = {
                str(local_log): local_log.read_text() if local_log.is_file() else None,
                f"{self.published_uri}/{MATCH_LOG}": self._remote_log(
                    self.published_uri, Path(scratch) / "published"
                ),
                f"{self.state_uri}/models/{MATCH_LOG}": self._remote_log(
                    f"{self.state_uri}/models", Path(scratch) / "state"
                ),
            }
        latest = latest_match_log(logs)
        self.store.mkdir(parents=True, exist_ok=True)
        self.size_records.mkdir(parents=True, exist_ok=True)
        only_generations = ("--exclude", "*", "--include", GENERATIONS)
        self._sync(f"{self.published_uri}/", f"{self.store}/", *only_generations)
        self._sync(f"{self.state_uri}/selfplay/", f"{self.size_records}/")
        state_store = ("--exclude", MATCH_LOG, "--exclude", TEST_LOG)
        self._sync(f"{self.state_uri}/models/", f"{self.store}/", *state_store)
        if latest is not None and latest != logs[str(local_log)]:
            local_log.write_text(latest)
        self.pulled, self.published = True, published
        records = len(list(self.size_records.rglob("*.json")))
        matches = len(list(self.store.glob(f"candidates/*/{PROGRESS_FILE}")))
        say(f"state: {records} self-play records, {matches} interrupted matches")

    def push(self, say: Say) -> None:
        """The store's unpublished part and the records to the state, once it is pulled; a
        failed sync, or one that takes more than `push_seconds`, is reported, not raised."""
        if not self.pulled:
            return
        published = [arg for g in self.published for arg in ("--exclude", f"{g}/*")]
        parts = [arg for part in STORE_PARTS for arg in ("--include", part)]
        mirrors: list[tuple[str, str, list[str]]] = [
            (f"{self.store}/", f"{self.state_uri}/models/", ["--exclude", "*", *parts, *published]),
            (f"{self.size_records}/", f"{self.state_uri}/selfplay/", []),
        ]
        for source, target, filters in mirrors:
            try:
                filters = [*filters, *HIDDEN]
                self._sync(source, target, "--delete", *filters, timeout=self.push_seconds)
            except StateError as error:
                say(f"the push to {target} failed: {error}")

    def _remote_log(self, prefix: str, directory: Path) -> str | None:
        """The match log under `prefix`, None if there is none."""
        self._sync(f"{prefix}/", f"{directory}/", "--exclude", "*", "--include", MATCH_LOG)
        path = directory / MATCH_LOG
        return path.read_text() if path.is_file() else None

    def _sync(self, source: str, target: str, *filters: str, timeout: float | None = None) -> None:
        self.aws(["s3", "sync", QUIET, *filters, source, target], timeout)
