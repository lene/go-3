"""training-dashboard: watch and steer the training runs from a page on this machine.

Run from `training/` with the operator's AWS profile, `training-dashboard --profile <profile>`,
and open the address it prints. It serves a JSON API and the built front end
(`training/dashboard/dist`) on 127.0.0.1 only, with no login. The API reads the model bucket
(the ledger, the host logs and the state's match log), the instance state of the runs' hosts,
the local run logs (`runs/`) and the local store, and acts through `cloud.py`:

- a launch runs a commit given, or the head of a branch, which the page picks from GitHub's list
  of the repository's branches (`branches`, read again after 5 minutes, without a token);
- a launch is planned first (the offers, the reservation and the month's cost, through
  `plan_run`) and launched only when the page confirms that plan, which planned again must
  offer the same hosts at the same or a lower price;
- one host runs per size: a launch confirmed for a size whose host runs is queued in the bucket,
  `training/control/queue.json`, where every dashboard shows it and can cancel it, and the
  watcher starts it once that size's host has ended, planned again, on the offers that reserve
  at most the highest reservation confirmed and still fit the limits;
- a cloud run stops through its stop marker, which its host sees within a minute; a local run
  stops with TERM to its process group; both go on from there in the next run;
- a local run gets the model bucket, so it pulls and pushes its size's state there and publishes
  its promotions like a host; one run per size, local or cloud: a local start of a size whose
  cloud run runs is refused, and so is a cloud plan of a size that runs locally;
- a reclaimed cloud run, one whose log has the spot interruption line, is relaunched with the
  commit, hours and loop arguments of its ledger entry up to the number of relaunches the page
  set for it, by a watcher in this process: it works only while the dashboard runs. Without
  capacity a relaunch is tried again every 20 minutes, 9 times at most. A relaunch is claimed
  in the bucket first, so that one dashboard relaunches a run; a claim that its holder did not
  refresh for 40 minutes is taken over. The watcher also settles each cloud run that ended in
  the ledger, with its cost: its elapsed time at its max price plus the overhead;
- the monthly limit is written to its SSM parameter, which `cloud-run` reads too, if it is at least
  the per-run limit and what the month counts already; Terraform sets only its first value;
- the watcher writes the public status (`status.py`) of each size whose latest run is local, and
  the month's, to the status bucket;
- "create generation 0" of a training size without one in the bucket exports it and publishes it
  as a job of the launches' worker (`generation_zero.py`), after which the size launches.

What the dashboard keeps of a cloud run (its relaunches, tries and stop request) is in the
bucket, `training/control/<run id>/state.json`, so every dashboard on every checkout sees the
same; on its start the dashboard copies there what its `runs/dashboard.json` held before.

It also lists each size's generations, of the local store and of the bucket, with their
promotion matches, training metrics and ratings, and plays test matches of a local generation
against bots or another generation, on the engine or on a server (`evaluation.py`).

Launches and relaunches run one at a time in a worker thread (`launches.py`), test matches in one
of their own. Bucket reads are cached for 30 s (`sources.py`) and the spot price survey until the
page refreshes it.
"""

import argparse
import contextlib
import fcntl
import json
import math
import mimetypes
import re
import shlex
import socket
import subprocess  # nosec B404: the front end's own build, never a page's text
import sys
import threading
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from go3d_training import cloud, loop, runs, status
from go3d_training.evaluation import (
    MAX_GAMES,
    MAX_SIMULATIONS,
    SERVER_MAX_GAMES,
    STRATEGIES,
    Generations,
    TestMatches,
)
from go3d_training.generation_zero import GenerationZero
from go3d_training.launches import (
    DEFAULT_BRANCH,
    HOST_CHOICES,
    MAX_RELAUNCHES,
    RELAUNCH_TRIES,
    Job,
    Launches,
    job_json,
    offer_json,
)
from go3d_training.sources import (
    Bucket,
    DashboardError,
    LaunchQueue,
    LocalProcesses,
    RunSources,
    RunStates,
    Settings,
    TtlCache,
    iso,
    parse_iso,
    state_match_log_key,
    utc_now,
)
from go3d_training.store import match_log_path
from go3d_training.train import CPU, CUDA, TRAINING_SIZES

PROGRAM = "training-dashboard"
HOST = "127.0.0.1"
DEFAULT_PORT = 8765
TRAINING_DIR = Path(__file__).resolve().parents[1]
# the checkout, whatever directory the dashboard is started in: the paths that follow do not
# depend on it (sbt in the wrong directory fails with a launcher error)
REPOSITORY_ROOT = TRAINING_DIR.parent
FRONT_END_DIR = TRAINING_DIR / "dashboard"
DEFAULT_STATIC = FRONT_END_DIR / "dist"
# what a build of the front end is made of; a newer one than the build makes it stale
FRONT_END_SOURCES = ("src", "index.html", "package.json", "package-lock.json", "vite.config.ts")
SETTINGS_FILE = "dashboard.json"
LOCK_FILE = ".dashboard.lock"
LIMITS_SECONDS = 300
LIMITS_KEY = "limits"
STATUS_BUCKET_KEY = "status-bucket"
LOG_TAIL_LINES = 200
# a host that has not logged the stop this long after its marker ignores it
STOP_NOTICE = timedelta(minutes=3)
# how often the watcher looks for reclaimed runs
WATCH_SECONDS = 60
# a request that changes something carries this header, which no other site's page can send
REQUEST_HEADER = "X-Training-Dashboard"
# the largest body of a request, far above any form's
MAX_BODY = 64 * 1024
# the kind of the job that exports and publishes a size's generation 0
GENERATION_ZERO_JOB = "generation 0"
AUTO_RELAUNCH_NOTE = (
    "queued launches, and relaunches of runs from before 0.8.7, work only while a dashboard runs"
)
# the loop options that the launch and local forms show as fields, by their LoopOptions names
LOOP_FIELDS = (
    "promotions",
    "max_rejections",
    "selfplay_games",
    "match_games",
    "threshold",
    "simulations",
    "parallel",
)
GITHUB_REPOSITORY = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?")
GITHUB_COMMITS = "https://api.github.com/repos/{repository}/commits/{ref}"
GITHUB_BRANCHES = "https://api.github.com/repos/{repository}/branches?per_page=100"
GITHUB_JSON = "application/vnd.github+json"
GITHUB_TIMEOUT_SECONDS = 10
# the most pages of 100 branches read; GitHub allows 60 unauthenticated calls an hour
GITHUB_BRANCH_PAGES = 10
GITHUB_NEXT_PAGE = re.compile(r'<([^>]+)>;\s*rel="next"')
# a next page is followed only on GitHub's API
GITHUB_API = "https://api.github.com/"
# the branch list of the launch form is asked of GitHub again after this long
BRANCHES_SECONDS = 300
BRANCHES_KEY = "branches"
# a branch name of the launch form: path segments of word characters, dots and dashes
BRANCH_NAME = re.compile(r"[\w.-]+(?:/[\w.-]+)*")
STOP_IGNORED = (
    "no stop in the host's log 3 min after the marker: a host launched with a bootstrap "
    "before the stop marker ignores it; terminate it by hand (aws ec2 terminate-instances "
    "--instance-ids {instance} --region {region}), which loses the state since its last push"
)


@dataclass(frozen=True)
class Config:
    """Where the dashboard reads and writes. `stack` has the environment, the region of the
    stack and the profile; its commit, hours, size and loop arguments are a launch's."""

    stack: cloud.RunOptions
    runs: Path
    models: Path
    repository: Path
    static: Path = DEFAULT_STATIC
    # how the test matches run their JVMs, as the promotion loop does
    sbt: str = loop.DEFAULT_SBT
    device: str = CUDA
    parallel: int = loop.DEFAULT_PARALLEL


def _github_name(repository: str) -> str:
    """The owner and name of `repository` on GitHub, as its API names it."""
    match = GITHUB_REPOSITORY.fullmatch(repository)
    if not match:
        raise DashboardError(f"{repository} is not a GitHub repository")
    return match[1]


def _github_get(url: str, accept: str, what: str, missing: str) -> tuple[str, str | None]:
    """The body of an unauthenticated GET of GitHub's API, and its link to the next page; a
    refusal names `what` was asked for, and `missing` is the error if GitHub has none of it."""
    request = urllib.request.Request(url, headers={"Accept": accept})
    try:
        # an https URL to GitHub's API, built by the callers
        with urllib.request.urlopen(request, timeout=GITHUB_TIMEOUT_SECONDS) as answer:  # noqa: S310  # nosec B310
            next_page = GITHUB_NEXT_PAGE.search(answer.headers.get("Link") or "")
            followed = next_page[1] if next_page and next_page[1].startswith(GITHUB_API) else None
            return answer.read().decode(), followed
    except urllib.error.HTTPError as error:
        if error.code in (HTTPStatus.NOT_FOUND, HTTPStatus.UNPROCESSABLE_ENTITY):
            raise DashboardError(missing) from error
        raise DashboardError(_github_refusal(error, what)) from error
    except OSError as error:
        raise DashboardError(f"GitHub does not answer for {what}: {error}") from error


def _github_refusal(error: urllib.error.HTTPError, what: str) -> str:
    """Why GitHub refused, with the end of its rate limit if that is why."""

    def header(name: str) -> str:
        return str(error.headers.get(name, "")) if error.headers is not None else ""

    limited = error.code in (HTTPStatus.FORBIDDEN, HTTPStatus.TOO_MANY_REQUESTS)
    if limited and header("X-RateLimit-Remaining") == "0":
        reset = header("X-RateLimit-Reset")
        until = (
            f" until {datetime.fromtimestamp(int(reset), UTC):%H:%M} UTC" if reset.isdigit() else ""
        )
        return f"GitHub's rate limit for this address is used up{until}: {what} cannot be read"
    return f"GitHub answers {error.code} for {what}: {error.reason}"


def github_commit(repository: str, ref: str) -> str:
    """The full hash of `ref`, a branch or a commit, in `repository` on GitHub. The host clones it
    from there, so a commit that was never pushed would fail on the host, after its boot."""
    url = GITHUB_COMMITS.format(repository=_github_name(repository), ref=urllib.parse.quote(ref))
    missing = f"{ref} is not on GitHub ({repository}): push it first"
    body, _ = _github_get(url, "application/vnd.github.sha", ref, missing)
    return body.strip()


def github_branches(repository: str) -> list[str]:
    """The branches of `repository` on GitHub, master first and the others by name."""
    url: str | None = GITHUB_BRANCHES.format(repository=_github_name(repository))
    names: list[str] = []
    for _ in range(GITHUB_BRANCH_PAGES):
        if url is None:
            break
        what = f"the branches of {repository}"
        body, url = _github_get(url, GITHUB_JSON, what, f"{repository} is not on GitHub")
        names.extend(_branch_names(body))
    return branch_order(names)


def _branch_names(body: str) -> list[str]:
    """The names of a page of GitHub's branch list."""
    try:
        page = json.loads(body)
    except ValueError:
        page = None
    if not isinstance(page, list) or not all(
        isinstance(branch, dict) and isinstance(branch.get("name"), str) for branch in page
    ):
        raise DashboardError("GitHub's answer is not a branch list")
    return [branch["name"] for branch in page]


def branch_order(names: Sequence[str]) -> list[str]:
    """Branch names once each, master first and the others by name."""
    unique = sorted(set(names))
    first = [DEFAULT_BRANCH] if DEFAULT_BRANCH in unique else []
    return first + [name for name in unique if name != DEFAULT_BRANCH]


class Dashboard:
    """What the API does, apart from HTTP."""

    def __init__(
        self,
        config: Config,
        aws: cloud.Aws,
        clock: cloud.Clock = utc_now,
        processes: LocalProcesses | None = None,
        github: Callable[[str, str], str] = github_commit,
        branches: Callable[[str], list[str]] = github_branches,
    ) -> None:
        self.config = config
        self.aws = aws
        self.clock = clock
        self.processes = processes or LocalProcesses()
        self.github = github
        self.github_branches = branches
        # the stop requests of the local runs; the state of the cloud runs is in the bucket
        self.local_settings = Settings(config.runs / SETTINGS_FILE)
        self.sources = RunSources(config.stack, config.runs, aws, clock, self.processes)
        self.run_states = RunStates(self.sources.bucket)
        self.launches = Launches(
            config.stack,
            aws,
            self.sources,
            self.run_states,
            dashboard_id(config.runs),
            LaunchQueue(self.sources.bucket),
            lambda ref: self.github(config.stack.repository, ref),
        )
        self.limits: TtlCache[cloud.Limits] = TtlCache(clock, LIMITS_SECONDS)
        # GitHub's answer only: a refusal is asked again on the next request
        self.branch_list: TtlCache[list[str]] = TtlCache(clock, BRANCHES_SECONDS)
        self.status_bucket: TtlCache[str | None] = TtlCache(clock, LIMITS_SECONDS)
        self.status = status.StatusWriter(
            aws, self._status_bucket, config.stack.stack_region, clock
        )
        self.price_state: dict[str, Any] | None = None
        self.prices_lock = threading.Lock()
        self.local_lock = threading.Lock()
        self.local_pid: int | None = None
        self.generations = Generations(config.models, self.sources.bucket)
        self.tests = TestMatches(
            config.models,
            config.runs,
            config.repository,
            config.sbt,
            config.device,
            config.parallel,
            clock=clock,
            state_tests=self.generations.state_tests,
        )
        self.generation_zero = GenerationZero(
            config.models,
            config.repository,
            config.sbt,
            _aws_environment(config.stack),
            TRAINING_DIR,
        )

    def bucket(self) -> Bucket:
        return self.sources.bucket()

    def migrate(self) -> list[str]:
        """Copy the state of the cloud runs in `runs/dashboard.json` that have none in the bucket
        yet; the file stays as it is."""
        return self.run_states.migrate(self.local_settings.get_all())

    def _states(self, run: runs.Run) -> RunStates | Settings:
        return self.run_states if run.kind == runs.CLOUD else self.local_settings

    def branches(self) -> dict[str, Any]:
        """The repository's branches on GitHub for the launch form, master first, read again
        after `BRANCHES_SECONDS`; a refusal of GitHub is the error."""
        repository = self.config.stack.repository
        listed = self.branch_list.get(BRANCHES_KEY, lambda: self.github_branches(repository))
        return {"branches": listed}

    def plan_launch(self, form: dict[str, Any]) -> dict[str, Any]:
        """The offers, the reservation and the month of the launch of a form."""
        return self.launches.plan(*self._launch_options(form))

    def confirm_launch(self, plan_id: str) -> dict[str, Any]:
        return self.launches.confirm(plan_id)

    def cancel_queued(self, queue_id: str) -> dict[str, Any]:
        return self.launches.cancel(queue_id)

    def jobs_view(self) -> dict[str, Any]:
        return self.launches.jobs_view()

    def work_once(self, timeout: float | None = None) -> bool:
        return self.launches.work_once(timeout)

    def watch(self) -> None:
        """The launches' watcher, then the public status of the local runs and the month."""
        try:
            self.launches.watch()
        finally:
            self.publish_status()

    def publish_status(self) -> None:
        """Write the status of each size whose latest run is local, and the month's, to the
        status bucket, each on its own: one that fails is reported, and the others and the
        watcher go on."""
        now = self.clock()
        found: list[runs.Run] = []
        if self._status_step("runs", lambda: found.extend(self._all_runs())):
            for size, run in status.latest_local_runs(found).items():
                self._status_step(status.status_key(size), partial(self._write_size, size, run))
        self._status_step(status.MONTH_KEY, lambda: self._write_month(now))

    def _all_runs(self) -> list[runs.Run]:
        return [run for run, _ in self.sources.cloud_runs()] + self.sources.local_runs()

    def _write_size(self, size: int, run: runs.Run) -> None:
        public = status.run_status(run)
        match_log = self._local_match_log(run)
        self.status.write(
            status.status_key(size), status.size_status(size, public, match_log, self.clock())
        )

    def _write_month(self, now: datetime) -> None:
        ledger = self.bucket().read(cloud.ledger_key(now)) or ""
        month = status.month_status(cloud.month_cost(ledger), self._limits(), now)
        self.status.write(status.MONTH_KEY, month)

    def _status_step(self, what: str, step: Callable[[], Any]) -> bool:
        """Run one step of the status; whether it succeeded, its failure reported."""
        try:
            step()
        except (cloud.CloudError, OSError) as error:
            print(
                f"{PROGRAM}: the public status ({what}) cannot be written: {error}", file=sys.stderr
            )
            return False
        return True

    def _limits(self) -> cloud.Limits:
        stack = self.config.stack
        return self.limits.get(LIMITS_KEY, lambda: cloud.read_limits(self.aws, stack))

    def _status_bucket(self) -> str | None:
        stack = self.config.stack
        return self.status_bucket.get(
            STATUS_BUCKET_KEY, lambda: cloud.status_bucket(self.aws, stack)
        )

    def runs_view(self) -> dict[str, Any]:
        now = self.clock()
        found = [run for run, _ in self.sources.cloud_runs()] + self.sources.local_runs()
        return {
            "now": iso(now),
            "note": AUTO_RELAUNCH_NOTE,
            "runs": [self._run_json(run, now) for run in runs.newest_first(found)],
        }

    def _run_json(self, run: runs.Run, now: datetime) -> dict[str, Any]:
        fields = runs.to_json(run)
        settings = self._states(run).get(run.run_id)
        if run.kind == runs.CLOUD:
            allowed, used = settings.get("relaunches", 0), settings.get("used", 0)
            if run.group is not None:
                allowed, used = run.relaunches, max(run.hosts - 1, 0)
            fields["relaunch"] = {
                "allowed": allowed,
                "used": used,
                "tries": settings.get("tries", 0),
                "max_tries": RELAUNCH_TRIES,
                "next_try": settings.get("next_try"),
                "last_error": settings.get("last_error"),
                "gave_up": settings.get("gave_up", False),
                "relaunched_as": settings.get("relaunched_as"),
                "parent": settings.get("parent"),
                "pending": run.run_id in self.launches.relaunching,
            }
        requested = settings.get("stop_requested_at")
        fields["stop_requested_at"] = requested
        late = requested is not None and now - parse_iso(requested) >= STOP_NOTICE
        if run.kind == runs.CLOUD and late and run.running and not run.stop_requested:
            instance = run.instance_id or "<instance>"
            fields["stop_note"] = STOP_IGNORED.format(instance=instance, region=run.region)
        else:
            fields["stop_note"] = None
        return fields

    def run_detail(self, run_id: str) -> dict[str, Any]:
        run, _ = self.sources.find(run_id)
        if run.kind == runs.LOCAL:
            text: str | None = (self.config.runs / f"{run_id}{loop.LOG_SUFFIX}").read_text(
                errors="replace"
            )
            match_log = self._local_match_log(run)
        else:
            text = self.bucket().read(cloud.log_key(run_id))
            match_log = self._cloud_match_log(run)
        return {
            "run": self._run_json(run, self.clock()),
            "log": runs.tail(text, LOG_TAIL_LINES) if text is not None else [],
            "matches": runs.matches_of(run, match_log),
        }

    def _local_match_log(self, run: runs.Run) -> str:
        if run.size is None:
            return ""
        path = match_log_path(self.config.models, run.size)
        return path.read_text() if path.is_file() else ""

    def _cloud_match_log(self, run: runs.Run) -> str:
        if run.size is None:
            return ""
        return self.bucket().read(state_match_log_key(run.size)) or ""

    def month(self) -> dict[str, Any]:
        now = self.clock()
        key = cloud.ledger_key(now)
        ledger = self.bucket().read(key) or ""
        limits = self._limits()
        # the figure of the one limit check, cloud.check_limits
        cost = cloud.month_cost(ledger)
        return {
            "month": f"{now:%Y-%m}",
            "reserved_usd": cost.reserved_usd,
            "settled_usd": cost.settled_usd,
            "counted_usd": cost.usd,
            "remaining_usd": limits.month_usd - cost.usd,
            "month_limit_usd": limits.month_usd,
            "run_limit_usd": limits.run_usd,
        }

    def set_month_limit(self, form: dict[str, Any]) -> dict[str, Any]:
        """Write the monthly limit of a form, if it is at least the per-run limit and what the
        month counts already (`cloud.month_cost` of the ledger, read fresh); the month with it.
        A refused value writes nothing."""
        usd = _number(form.get("month_limit_usd"), "monthly limit")
        if not math.isfinite(usd):
            raise DashboardError("the monthly limit must be a number")
        stack = self.config.stack
        limits = cloud.read_limits(self.aws, stack)
        asked = f"the monthly limit of {_as_entered(usd)} USD"
        if usd < limits.run_usd:
            run_limit = f"the per-run limit of {limits.run_usd:.2f} USD"
            raise DashboardError(f"{asked} must be at least {run_limit}")
        bucket = self.bucket()
        key = cloud.ledger_key(self.clock())
        ledger, _ = cloud.read_ledger(self.aws, bucket.name, bucket.region, key)
        counted = _cents_up(cloud.month_cost(ledger).usd)
        if usd < counted:
            spent = f"the {counted:.2f} USD this month counts already"
            raise DashboardError(f"{asked} must be at least {spent}")
        cloud.write_month_limit(self.aws, stack, usd)
        self.limits.forget(lambda cached: cached == LIMITS_KEY)
        return self.month()

    def prices(self, refresh: bool = False) -> dict[str, Any]:
        """The cheapest offers of the last survey; a survey that fails keeps them."""
        with self.prices_lock:
            if refresh or self.price_state is None:
                self.price_state = self._survey(self.price_state)
            return self.price_state

    def _survey(self, last: dict[str, Any] | None) -> dict[str, Any]:
        now = self.clock()
        kept = last or {
            "offers": [],
            "gpus": {},
            "excluded_by_errors": [],
            "no_scores": None,
            "surveyed_at": None,
        }
        try:
            regions = cloud.enabled_regions(self.aws, self.config.stack)
            surveys = cloud.survey(self.aws, regions, now)
        except cloud.CloudError as error:
            return {**kept, "error": str(error), "failed_at": iso(now)}
        failed = cloud.excluded_by_errors(surveys)
        if not any(survey.offers for survey in surveys) and failed:
            errors = "; ".join(e for s in surveys for e in s.errors)
            return {**kept, "error": f"no offer, AWS errors: {errors}", "failed_at": iso(now)}
        scores, no_scores = cloud.scores_or_reason(self.aws, surveys)
        offers = cloud.ranked(surveys, scores)
        return {
            "offers": [offer_json(offer) for offer in offers[: cloud.TOP_OFFERS]],
            "gpus": gpu_summary(offers),
            "excluded_by_errors": failed,
            "no_scores": no_scores,
            "surveyed_at": iso(now),
            "error": None,
        }

    def defaults(self) -> dict[str, Any]:
        return {
            "sizes": list(TRAINING_SIZES),
            "environment": self.config.stack.environment,
            "note": AUTO_RELAUNCH_NOTE,
            "max_relaunches": MAX_RELAUNCHES,
            "host_choices": list(HOST_CHOICES),
            "strategies": list(STRATEGIES),
            "max_games": MAX_GAMES,
            "server_max_games": SERVER_MAX_GAMES,
            "max_simulations": MAX_SIMULATIONS,
            "simulations": loop.DEFAULT_SIMULATIONS,
            "loop_options": loop_options(),
        }

    def _launch_options(self, form: dict[str, Any]) -> tuple[cloud.RunOptions, int, bool, str]:
        """The options of a launch form, its relaunches, whether it named the commit, and its
        branch, whose head runs if it named none; a commit given overrides the branch."""
        given = str(form.get("commit", "")).strip()
        if given and not cloud.COMMIT.fullmatch(given):
            raise DashboardError(f"{given!r} is not a commit hash (7 to 40 hex digits)")
        branch = _form_branch(form.get("branch"))
        hours = _number(form.get("hours"), "hours")
        if not 0 < hours < math.inf:
            raise DashboardError("the hours must be more than 0")
        relaunches = _count(form.get("relaunches", 0), "relaunches", MAX_RELAUNCHES)
        bid = _bid(form.get("max_price_usd"))
        choice = form.get("host_choice") or None
        if choice is not None and choice not in HOST_CHOICES:
            raise DashboardError(f"the host must be one of {', '.join(HOST_CHOICES)}, or none")
        size, args = _loop_args(form)
        try:
            cloud.host_loop_options(args)
        except cloud.CloudError as error:
            raise DashboardError(f"loop arguments: {error}") from error
        stack = self.config.stack
        commit = self.github(stack.repository, given or branch)
        options = replace(
            stack,
            commit=commit,
            hours=hours,
            loop_args=tuple(args),
            size=size,
            max_price=bid,
            instance_type=choice,
            relaunches=relaunches,
        )
        return options, relaunches, bool(given), branch

    def stop(self, run_id: str) -> dict[str, Any]:
        run, _ = self.sources.find(run_id)
        if not run.running:
            raise DashboardError(f"run {run_id} has ended: {run.outcome}")
        now = self.clock()
        if run.outcome == runs.WAITING:
            bucket = self.bucket()
            waiting = cloud.Host(str(run.region), str(run.group), "", run.outcome, run_id)
            written = cloud.end_waiting_run(self.aws, bucket.name, bucket.region, waiting, now)
            bucket.wrote(cloud.log_key(run_id), written)
        elif run.kind == runs.CLOUD:
            bucket = self.bucket()
            cloud.request_stop(self.aws, bucket.name, bucket.region, run_id, now)
        elif run.pid is not None:
            try:
                self.processes.terminate(run.pid)
            except OSError as error:
                raise DashboardError(f"the loop {run.pid} cannot be stopped: {error}") from error
        else:
            raise DashboardError(f"run {run_id} names no process")
        self._states(run).update(run_id, stop_requested_at=iso(now))
        return {"run_id": run_id, "stop_requested_at": iso(now)}

    def set_relaunches(self, run_id: str, form: dict[str, Any]) -> dict[str, Any]:
        run, _ = self.sources.find(run_id)
        if run.kind != runs.CLOUD:
            raise DashboardError("only a cloud run is relaunched")
        if run.group is not None:
            raise DashboardError("the relaunches of a run with a group are fixed at its launch")
        count = _count(form.get("count"), "relaunches", MAX_RELAUNCHES)
        used = self.run_states.get(run_id).get("used", 0)
        if count < used:
            raise DashboardError(f"the run's chain has used {used} relaunches already")
        return self.run_states.update(run_id, relaunches=count)

    def create_generation_zero(self, size_text: str) -> dict[str, Any]:
        """Queue the export and publish of generation 0 of a training size that has none in the
        bucket (`generation_zero.py`); the job, which the job list shows."""
        size = _training_size(size_text)
        bucket = self.bucket()
        key = cloud.generation_zero_key(size)
        if cloud.exists(self.aws, bucket.name, bucket.region, key):
            raise DashboardError(f"size {size} has generation 0 already")

        def create(job: Job) -> None:
            try:
                self.generation_zero.create(size, bucket.name, job.lines.append)
            finally:
                # the Generations panel lists the bucket's generation 0 at its next refresh
                bucket.changed(key)

        description = f"{cloud.CREATE_GENERATION_ZERO} of size {size}"
        return job_json(self.launches.submit(GENERATION_ZERO_JOB, description, create, size))

    def start_local(self, form: dict[str, Any]) -> dict[str, Any]:
        """Start a local loop with the model bucket, so that it goes on from the size's state
        there, pushes its own and publishes its promotions like a host; refused while a local
        run or a cloud run of the size runs."""
        size, args = _loop_args(form)
        parsed = _parsed_loop_args(args)
        if parsed.log is not None:
            raise DashboardError("the dashboard gives the run log: leave --log out")
        if parsed.bucket is not None:
            raise DashboardError("the dashboard gives the model bucket: leave --bucket out")
        if parsed.bot_series:
            raise DashboardError(
                "a local run plays no bot series by itself: start it from the Generations panel"
            )
        # the lock and the started pid cover a loop that has not written its pid line yet
        with self.local_lock:
            started = self.local_pid
            running = [run.run_id for run in self.sources.local_runs() if run.running]
            if started is not None and self.processes.alive(started):
                running.append(f"pid {started}")
            if running:
                raise DashboardError(f"a local run is running already: {', '.join(running)}")
            cloud_runs = [run for run, _ in self.sources.cloud_runs() if run.running]
            busy = [_cloud_run_text(run) for run in cloud_runs if run.size == size]
            if busy:
                raise DashboardError(f"size {size} runs in the cloud: {'; '.join(busy)}")
            bucket = self.bucket()
            now = self.clock()
            log = loop.default_log(self.config.runs, now, size).resolve()
            command = [
                *(sys.executable, "-m", "go3d_training.loop", *args),
                *("--bucket", bucket.name, "--log", str(log)),
            ]
            environment = _aws_environment(self.config.stack)
            self.local_pid = self.processes.start(command, TRAINING_DIR, log, environment)
        return {"run_id": log.stem, "pid": self.local_pid}


def _cloud_run_text(run: runs.Run) -> str:
    host = f", host {run.instance_id}" if run.instance_id else ""
    return f"run {run.run_id} ({run.outcome}{host})"


def _aws_environment(stack: cloud.RunOptions) -> dict[str, str]:
    """What a local loop's AWS calls need besides this process's environment: the dashboard's
    profile, and the stack's region, that of the model bucket."""
    region = {"AWS_REGION": stack.stack_region, "AWS_DEFAULT_REGION": stack.stack_region}
    return {**region, **({"AWS_PROFILE": stack.profile} if stack.profile else {})}


def dashboard_id(runs_dir: Path) -> str:
    """The name of a dashboard in its relaunch claims: its machine and its runs directory, which
    one dashboard uses at a time (`single_instance`), so that a dashboard restarted on them goes
    on with the relaunches it claimed."""
    return f"{socket.gethostname()}:{runs_dir.resolve()}"


def loop_options() -> list[dict[str, Any]]:
    """The loop options of the forms' fields, from the loop's own parser: each one's name, option,
    default (None for --promotions, which has none) and help."""
    actions = {action.dest: action for action in loop.option_parser()._actions}
    return [
        {
            "name": name,
            "option": actions[name].option_strings[0],
            "default": actions[name].default,
            "help": actions[name].help or "",
        }
        for name in LOOP_FIELDS
    ]


def _number(value: Any, name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as error:
        raise DashboardError(f"the {name} must be a number") from error


def _form_branch(value: Any) -> str:
    """The branch of a launch form, master if it gives none."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_BRANCH
    branch = str(value).strip()
    if not isinstance(value, str) or not BRANCH_NAME.fullmatch(branch) or ".." in branch:
        raise DashboardError(f"{branch!r} is not a branch name")
    return branch


def _bid(value: Any) -> float | None:
    """The spot bid of a form, rounded down to a hundredth of a cent; None if it gives none."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise DashboardError(cloud.BID_REFUSAL)
    try:
        bid = cloud.spot_bid(_number(value, "spot bid"))
    except DashboardError:
        bid = None
    if bid is None:
        raise DashboardError(cloud.BID_REFUSAL)
    return bid


def _as_entered(usd: float) -> str:
    """`usd` with two decimals, or all of its own where two would round it (9.999 is not 10.00)."""
    return f"{usd:.2f}" if round(usd, 2) == usd else repr(usd)


def _cents_up(usd: float) -> float:
    """`usd` rounded up to a whole cent; a float's error above one, as a sum of the ledger's
    costs may have, is not rounded up."""
    return math.ceil(round(usd * 100, 6)) / 100


def _count(value: Any, name: str, most: int) -> int:
    number = _number(value, name)
    if not number.is_integer() or not 0 <= number <= most:
        raise DashboardError(f"the {name} must be a whole number from 0 to {most}")
    return int(number)


def _training_size(value: Any) -> int:
    """`value` as a training size, refused with the list if it is none."""
    size = _number(value, "size")
    if size not in TRAINING_SIZES:
        raise DashboardError(f"the size must be one of {', '.join(map(str, TRAINING_SIZES))}")
    return int(size)


def _loop_args(form: dict[str, Any]) -> tuple[int, list[str]]:
    """The size of a form and its loop arguments, the size in front."""
    size = _training_size(form.get("size"))
    try:
        args = ["--size", str(int(size)), *shlex.split(str(form.get("loop_args", "")))]
    except ValueError as error:
        raise DashboardError(f"loop arguments: {error}") from error
    # the loop's own parser, so that an abbreviation such as --siz is a --size too
    if _parsed_loop_args(args).size != size:
        raise DashboardError("give the size in its own field, not in the loop arguments")
    return int(size), args


def _parsed_loop_args(args: Sequence[str]) -> loop.LoopOptions:
    try:
        return loop.parse_loop_options(args)
    except loop.LoopError as error:
        raise DashboardError(f"loop arguments: {error}") from error


# HTTP


Route = Callable[["Dashboard", re.Match[str], dict[str, Any]], dict[str, Any]]

GET_ROUTES: list[tuple[re.Pattern[str], Route]] = [
    (re.compile(r"/api/runs"), lambda d, m, f: d.runs_view()),
    (re.compile(r"/api/runs/([^/]+)"), lambda d, m, f: d.run_detail(m.group(1))),
    (re.compile(r"/api/prices"), lambda d, m, f: d.prices()),
    (re.compile(r"/api/month"), lambda d, m, f: d.month()),
    (re.compile(r"/api/defaults"), lambda d, m, f: d.defaults()),
    (re.compile(r"/api/branches"), lambda d, m, f: d.branches()),
    (re.compile(r"/api/jobs"), lambda d, m, f: d.jobs_view()),
    (re.compile(r"/api/generations"), lambda d, m, f: d.generations.view()),
    (re.compile(r"/api/tests"), lambda d, m, f: d.tests.view()),
]
POST_ROUTES: list[tuple[re.Pattern[str], Route]] = [
    (re.compile(r"/api/prices"), lambda d, m, f: d.prices(refresh=True)),
    (re.compile(r"/api/month/limit"), lambda d, m, f: d.set_month_limit(f)),
    (re.compile(r"/api/launch/plan"), lambda d, m, f: d.plan_launch(f)),
    (re.compile(r"/api/launch/confirm"), lambda d, m, f: d.confirm_launch(str(f.get("plan_id")))),
    (re.compile(r"/api/queue/([^/]+)/cancel"), lambda d, m, f: d.cancel_queued(m.group(1))),
    (re.compile(r"/api/runs/([^/]+)/stop"), lambda d, m, f: d.stop(m.group(1))),
    (re.compile(r"/api/runs/([^/]+)/relaunches"), lambda d, m, f: d.set_relaunches(m.group(1), f)),
    (re.compile(r"/api/local"), lambda d, m, f: d.start_local(f)),
    (re.compile(r"/api/tests"), lambda d, m, f: d.tests.start(f)),
    (re.compile(r"/api/series/([^/]+)"), lambda d, m, f: d.tests.start_series(m[1])),
    (re.compile(r"/api/tests/([^/]+)/stop"), lambda d, m, f: d.tests.stop(m.group(1))),
    (re.compile(r"/api/generations/([^/]+)/zero"), lambda d, m, f: d.create_generation_zero(m[1])),
]
MISSING_FRONT_END = (
    "<!doctype html><title>training dashboard</title><p>The front end is not built: "
    "<code>cd training/dashboard; npm ci; npm run build</code>, then reload. The API is at "
    "<code>/api/runs</code>.</p>"
)


def _route(
    routes: list[tuple[re.Pattern[str], Route]], path: str
) -> tuple[Route, re.Match[str]] | None:
    """The route of `path`, and the match of its pattern."""
    for pattern, route in routes:
        match = pattern.fullmatch(path)
        if match:
            return route, match
    return None


def handler(dashboard: Dashboard, port: int) -> type[BaseHTTPRequestHandler]:
    """The request handler of the dashboard on `port`: the API under /api/, else the front end.

    Only requests for this host and port are served (against DNS rebinding), and a request that
    changes something needs a JSON body and the dashboard's header, which a page of another
    site cannot send without the dashboard's consent (against cross-site requests)."""
    hosts = {f"{HOST}:{port}", f"localhost:{port}"}
    # the dashboard serves plain HTTP on the loopback interface only, so its page's origin is http
    origins = {f"http://{host}" for host in hosts}  # NOSONAR

    class Handler(BaseHTTPRequestHandler):
        server_version = PROGRAM

        def log_message(self, format: str, *args: Any) -> None:
            pass  # no access log: the page polls every 30 s, which would flood the terminal

        def do_GET(self) -> None:
            if not self._trusted():
                return
            path = self.path.split("?", 1)[0]
            if path.startswith("/api/"):
                self._api(GET_ROUTES, path, {})
            else:
                self._static(path)

        def do_POST(self) -> None:
            if not self._trusted():
                return
            if self.headers.get(REQUEST_HEADER) != "1" or not self.headers.get(
                "Content-Type", ""
            ).startswith("application/json"):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": f"needs the {REQUEST_HEADER}"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "a bad Content-Length"})
                return
            if length > MAX_BODY:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "too large"})
                return
            try:
                form = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "the body is not JSON"})
                return
            if not isinstance(form, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "the body is not an object"})
                return
            self._api(POST_ROUTES, self.path.split("?", 1)[0], form)

        def _trusted(self) -> bool:
            origin = self.headers.get("Origin")
            if self.headers.get("Host") not in hosts or (origin and origin not in origins):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "not this dashboard's host"})
                return False
            return True

        def _api(
            self, routes: list[tuple[re.Pattern[str], Route]], path: str, form: dict[str, Any]
        ) -> None:
            found = _route(routes, path)
            if found is None:
                # the path is not echoed back: no request text in a response that needs none
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "no such API path"})
                return
            route, match = found
            try:
                self._send_json(HTTPStatus.OK, route(dashboard, match, form))
            except DashboardError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            except cloud.CloudError as error:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(error)})
            except Exception as error:
                traceback.print_exc()
                message = f"{type(error).__name__}: {error}"
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": message})

        def _static(self, path: str) -> None:
            root = dashboard.config.static.resolve()
            target = (root / (path.lstrip("/") or "index.html")).resolve()
            if not target.is_relative_to(root) or not target.is_file():
                target = root / "index.html"
            if not target.is_file():
                self._send(HTTPStatus.OK, MISSING_FRONT_END.encode(), "text/html; charset=utf-8")
                return
            kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self._send(HTTPStatus.OK, target.read_bytes(), kind)

        def _send_json(self, status: HTTPStatus, body: dict[str, Any]) -> None:
            self._send(status, json.dumps(body).encode(), "application/json")

        def _send(self, status: HTTPStatus, body: bytes, kind: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'"
            )
            self.end_headers()
            self.wfile.write(body)

    return Handler


def serve(dashboard: Dashboard, port: int) -> ThreadingHTTPServer:
    """The dashboard's server on 127.0.0.1, not started yet; port 0 takes a free one."""
    server = ThreadingHTTPServer((HOST, port), BaseHTTPRequestHandler)
    # the requests must name the port it is bound to
    server.RequestHandlerClass = handler(dashboard, server.server_address[1])
    return server


def _forever(action: Callable[[], Any], pause: float) -> Callable[[], None]:
    def run() -> None:
        while True:
            try:
                action()
            except Exception:
                traceback.print_exc()
            if pause:
                threading.Event().wait(pause)

    return run


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Serve the training dashboard on 127.0.0.1: every cloud and local run, "
        f"launches, stops and relaunches after a spot reclaim ({AUTO_RELAUNCH_NOTE}).",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--profile", help="the AWS CLI profile (default: the default chain)")
    parser.add_argument(
        "--environment", choices=cloud.ENVIRONMENTS, default=cloud.DEFAULT_ENVIRONMENT
    )
    parser.add_argument("--stack-region", default=cloud.DEFAULT_STACK_REGION)
    parser.add_argument("--repository", type=Path, default=REPOSITORY_ROOT)
    parser.add_argument("--runs", type=Path, default=REPOSITORY_ROOT / "runs", help="the run logs")
    parser.add_argument("--models", type=Path, default=REPOSITORY_ROOT / "models", help="the store")
    parser.add_argument(
        "--static",
        type=Path,
        default=DEFAULT_STATIC,
        help="the front end (default: built from training/dashboard if missing or out of date)",
    )
    parser.add_argument(
        "--sbt", default=loop.DEFAULT_SBT, help="the sbt command of the test matches"
    )
    parser.add_argument(
        "--device", choices=(CUDA, CPU), default=CUDA, help="where engine test matches run"
    )
    parser.add_argument(
        "--parallel",
        type=loop.positive_int,
        default=loop.DEFAULT_PARALLEL,
        help="games of an engine test match played at the same time",
    )
    return parser


@contextlib.contextmanager
def single_instance(runs_dir: Path) -> Iterator[None]:
    """Holds the lock of the run logs: a second dashboard on them, even on another port, would
    start and stop the same local runs, and would share the name of this one in the relaunch
    claims (`dashboard_id`), so both would relaunch the runs that it claimed."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    lock = runs_dir / LOCK_FILE
    with lock.open("w") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"{PROGRAM}: another {PROGRAM} uses {runs_dir} ({lock})") from None
        yield


def _newest(path: Path) -> float:
    """The latest modification time of a file or of the files under a directory; 0 if none."""
    files = [path] if path.is_file() else [file for file in path.rglob("*") if file.is_file()]
    return max((file.stat().st_mtime for file in files), default=0.0)


def gpu_summary(offers: Sequence[cloud.Offer]) -> dict[str, dict[str, Any]]:
    """Each GPU's cheapest price and best placement score over the offers, for the launch
    form's choice of GPU; the score is None if no offer of the GPU has one."""
    summary: dict[str, dict[str, Any]] = {}
    for offer in offers:
        known = summary.setdefault(offer.spec.gpu, {"price_usd": offer.price, "score": None})
        known["price_usd"] = min(known["price_usd"], offer.price)
        if offer.score is not None:
            known["score"] = max(known["score"] or 0, offer.score)
    return summary


def front_end_stale(front_end: Path = FRONT_END_DIR) -> bool:
    """Whether the front end's build is missing or older than its sources."""
    built = front_end / "dist" / "index.html"
    if not built.is_file():
        return True
    return any(_newest(front_end / name) > built.stat().st_mtime for name in FRONT_END_SOURCES)


def ensure_front_end(
    front_end: Path = FRONT_END_DIR,
    run: Callable[[Sequence[str], Path], int] = lambda command, cwd: subprocess.call(
        command, cwd=cwd
    ),
) -> None:
    """Build the front end (`npm ci` once, then `npm run build`) if it is missing or out of
    date, so that `uv run training-dashboard` is all it takes. Without npm or after a failed
    build, the dashboard still starts: its page then says that the front end is not built."""
    if not front_end_stale(front_end):
        return
    steps = [["npm", "run", "build"]]
    if not (front_end / "node_modules").is_dir():
        steps.insert(0, ["npm", "ci"])
    for step in steps:
        print(f"{PROGRAM}: building the front end: {' '.join(step)}", flush=True)
        try:
            code = run(step, front_end)
        except OSError as error:
            print(f"{PROGRAM}: cannot build the front end: {error}", flush=True)
            return
        if code != 0:
            print(f"{PROGRAM}: {' '.join(step)} exited with code {code}", flush=True)
            return


def main(
    argv: Sequence[str] | None = None,
    aws_factory: Callable[[str | None], cloud.Aws] = cloud.aws_cli,
) -> None:
    args = _parser().parse_args(argv)
    if not (args.repository / "build.sbt").is_file():
        raise SystemExit(f"{PROGRAM}: {args.repository} is not the go-3 checkout (no build.sbt)")
    if args.static == DEFAULT_STATIC:
        ensure_front_end()
    stack = cloud.RunOptions(
        commit="",
        hours=0,
        loop_args=(),
        size=0,
        environment=args.environment,
        stack_region=args.stack_region,
        profile=args.profile,
    )
    config = Config(
        stack,
        args.runs.resolve(),
        args.models.resolve(),
        args.repository.resolve(),
        args.static.resolve(),
        args.sbt,
        args.device,
        args.parallel,
    )
    with single_instance(config.runs):
        dashboard = Dashboard(config, aws_factory(args.profile))
        try:
            copied = dashboard.migrate()
        except cloud.CloudError as error:
            raise SystemExit(
                f"{PROGRAM}: cannot copy the run state to the bucket: {error}"
            ) from None
        if copied:
            print(f"{PROGRAM}: copied the state of {', '.join(copied)} to the bucket", flush=True)
        server = serve(dashboard, args.port)
        workers = (
            (dashboard.work_once, 0.0),
            (dashboard.watch, WATCH_SECONDS),
            (dashboard.tests.work_once, 0.0),
        )
        for action, pause in workers:
            threading.Thread(target=_forever(action, pause), daemon=True).start()
        port = server.server_address[1]
        print(f"{PROGRAM}: http://{HOST}:{port}/ ({AUTO_RELAUNCH_NOTE})", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            dashboard.tests.stop_all()
            server.server_close()
