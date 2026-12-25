"""The launches and relaunches of the training dashboard, through `cloud.py`.

A launch is planned first: `plan_run` checks the running hosts, generation 0, the offers and
the limits, and the page shows the offers and the reservation. A confirmed plan is planned again
and launched on the offers shown at the same or a lower price only. A launch with relaunches is
an Auto Scaling group (`cloud.start_group`), in which AWS starts the next host after a reclaim:
the dashboard relaunches none of its hosts, and need not run for it. A reclaimed run without a
group, as every run before 0.8.7, whose log has the spot interruption line, is relaunched with
the commit and loop arguments of its
ledger entry while its chain has relaunches left, for the hours and promotions that the runs of
the chain left of those of its first run; without capacity it is tried again every
`RELAUNCH_RETRY`, `RELAUNCH_TRIES` times at most. Before anything is spent, the relaunch is
claimed in the bucket for this dashboard, so that two dashboards on one bucket relaunch a run
once; the claim's holder refreshes it on every try, and a claim not refreshed for `CLAIM_STALE`
is taken over by the next dashboard that finds the run due. A run that ended is settled in the
ledger with its cost, once.

One run per size, local or cloud: a launch of a size that runs on this machine is refused at
its plan, and a queued launch or a relaunch of such a size waits until the local run has ended.
One host runs per size. A launch planned for a size whose host runs, whose run waits for its
relaunch, or that has launches queued already, is queued when it is confirmed: in the bucket
(`LaunchQueue`), oldest first per size, where every dashboard sees and can cancel it. The
watcher starts the oldest launch of a size once no host of the size runs and no relaunch of the
size is due or under way: it takes the entry out of the queue first, then plans the launch
again, on its branch's head as GitHub has it then if it was planned without a commit, and starts it
only on the offers that reserve at most the highest reservation of the offers confirmed; a launch
with a spot bid starts at the offers' price then, at or below its bid and within the limits. A
relaunch keeps the bid that the operator gave its chain, and every try of it leaves out the
instance type and zone the run was reclaimed from unless no other offer is usable. Launches and
relaunches run one at a time, in the order they were queued, by `work_once`.
"""

import math
import queue
import secrets
import sys
import threading
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, TypeGuard

from go3d_training import cloud, loop, runs
from go3d_training.sources import (
    DashboardError,
    LaunchQueue,
    RunSources,
    RunStates,
    iso,
    parse_iso,
)

# a plan that is not confirmed within this time is planned again
PLAN_LIFETIME = timedelta(minutes=10)
RELAUNCH_RETRY = timedelta(minutes=20)
RELAUNCH_TRIES = 9
# a relaunch claim that its holder did not refresh for this long, two tries, is taken over
CLAIM_STALE = 2 * RELAUNCH_RETRY
MAX_RELAUNCHES = cloud.MAX_RELAUNCHES
# a chain with fewer hours left is not relaunched: a host needs minutes to start its loop
RELAUNCH_MIN_HOURS = 0.5
# a launch without a commit or branch runs the head of this one, as GitHub has it when it starts
DEFAULT_BRANCH = "master"
# the GPUs a launch form may choose instead of the cheapest host; its relaunches keep the choice
HOST_CHOICES = ("L4", "T4")
# a queued launch of a size holds up the next one of the size this long after it started, until
# the host of the first shows in the host listings, or its start has failed
QUEUE_START_GUARD = timedelta(minutes=10)


# the states of a job
QUEUED, RUNNING, DONE, FAILED, STOPPED = "queued", "running", "done", "failed", "stopped"
ACTIVE = (QUEUED, RUNNING)
# the state of a launch in the bucket's queue, which waits for its size's host to end
WAITING = "waiting"
# the errors a job reports by their message alone; any other is a bug, reported with its type
KNOWN_ERRORS: tuple[type[Exception], ...] = (cloud.CloudError, DashboardError, OSError)


@dataclass
class Job:
    """A launch, a relaunch or the creation of a generation 0 in the worker thread, with the
    lines it reports; `size` is that of a job of one size, if it says it."""

    job_id: str
    kind: str
    description: str
    state: str = QUEUED
    lines: list[str] = field(default_factory=list)
    run_id: str | None = None
    error: str | None = None
    size: int | None = None


class Stopped(Exception):
    """A job that was stopped before it ended."""


class ClaimedElsewhere(DashboardError):
    """A relaunch whose claim another dashboard holds: it ends without a try."""


class NothingLeft(DashboardError):
    """A relaunch whose chain has used up its hours or promotions: there is none."""


def run_job(job: Job, action: Callable[[], None]) -> None:
    """Run `action` as `job`: its state ends as done, stopped or failed with the error, and no
    error ends the worker that runs it."""
    job.state = RUNNING
    try:
        action()
    except Stopped:
        job.state = STOPPED
    except KNOWN_ERRORS as error:
        job.state, job.error = FAILED, str(error)
    except Exception as error:  # a job's bug must not end the worker
        traceback.print_exc()
        job.state, job.error = FAILED, f"{type(error).__name__}: {error}"
    else:
        job.state = DONE


@dataclass(frozen=True)
class PendingLaunch:
    """A plan shown to the page, launched or queued when the page confirms it: queued if it
    names what it waits for, `queued_behind`. `commit_given` tells whether the form named the
    commit; a queued launch without one runs the head of `branch` as it is at its start.
    `reserved_usd` is the highest reservation of the offers shown, the most a queued launch
    without a spot bid may reserve at its start."""

    options: cloud.RunOptions
    relaunches: int
    offers: tuple[cloud.Offer, ...]
    expires: datetime
    commit_given: bool
    reserved_usd: float
    queued_behind: str | None
    branch: str = DEFAULT_BRANCH


def offer_json(offer: cloud.Offer) -> dict[str, Any]:
    return {
        "region": offer.region,
        "zone": offer.zone,
        "instance_type": offer.spec.name,
        "price_usd": offer.price,
        "score": offer.score,
        "vcpus": offer.spec.vcpus,
        "memory_gib": offer.spec.memory_mib // 1024,
        "gpu": offer.spec.gpu,
        "gpu_gib": offer.spec.gpu_mib // 1024,
        "description": offer.describe(),
    }


def approved(
    offers: Sequence[cloud.Offer], shown: Sequence[cloud.Offer]
) -> tuple[cloud.Offer, ...]:
    """The offers of a new plan that the page was shown, at the same or a lower price."""
    prices = {(o.region, o.zone, o.spec.name): o.price for o in shown}
    return tuple(
        offer
        for offer in offers
        if offer.price <= prices.get((offer.region, offer.zone, offer.spec.name), -math.inf)
    )


def within_reservation(
    offers: Sequence[cloud.Offer], options: cloud.RunOptions, confirmed_usd: float
) -> tuple[cloud.Offer, ...]:
    """The offers whose reservation is at most the one confirmed."""
    return tuple(o for o in offers if cloud.reserve(o, options).usd <= confirmed_usd)


def job_json(job: Job) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "kind": job.kind,
        "description": job.description,
        "state": job.state,
        "lines": list(job.lines),
        "run_id": job.run_id,
        "error": job.error,
        "size": job.size,
    }


def _hours_text(hours: Any) -> str:
    return f"{hours:g}" if isinstance(hours, int | float) else str(hours)


def _queued_description(entry: dict[str, Any]) -> str:
    size, hours = entry.get("size"), _hours_text(entry.get("hours"))
    commit = (
        entry.get("commit") if entry.get("commit_given") else f"{_entry_branch(entry)} at its start"
    )
    bid = entry.get("max_price_usd")
    bid_text = f", spot bid {bid:.4f} USD/h" if _is_number(bid) else ""
    return f"queued launch of size {size} for {hours} h ({commit}){bid_text}"


def queued_json(entry: dict[str, Any]) -> dict[str, Any]:
    """A launch of the bucket's queue as a job of the page, which can cancel it."""
    return {
        "job_id": entry.get("queue_id"),
        "kind": "launch",
        "description": _queued_description(entry),
        "state": WAITING,
        "lines": [f"when queued, it waited for {entry.get('queued_behind')}"],
        "run_id": None,
        "error": None,
        "size": entry.get("size"),
        "queued_at": entry.get("queued_at"),
        "queue_id": entry.get("queue_id"),
        "reserved_usd": entry.get("reserved_usd"),
    }


def _queued_text(count: int, size: int) -> str:
    launches = "launch" if count == 1 else "launches"
    return f"{count} queued {launches} of size {size}"


def _queue_entry(pending: PendingLaunch, now: datetime) -> dict[str, Any]:
    options = pending.options
    return {
        "queue_id": secrets.token_hex(8),
        "size": options.size,
        "hours": options.hours,
        "loop_args": list(options.loop_args),
        "commit": options.commit,
        "commit_given": pending.commit_given,
        "branch": pending.branch,
        "max_price_usd": options.max_price,
        "host_choice": options.instance_type,
        "relaunches": pending.relaunches,
        "reserved_usd": pending.reserved_usd,
        "queued_at": iso(now),
        "queued_behind": pending.queued_behind,
    }


class Launches:
    """The plans shown to the page, the launches and relaunches queued, and the watcher.
    `owner` names this dashboard in the relaunch claims it makes; `resolve` gives the full
    hash of a branch or commit on GitHub, as the host clones it."""

    def __init__(
        self,
        stack: cloud.RunOptions,
        aws: cloud.Aws,
        sources: RunSources,
        states: RunStates,
        owner: str,
        launch_queue: LaunchQueue,
        resolve: Callable[[str], str],
    ) -> None:
        self.stack = stack
        self.aws = aws
        self.clock = sources.clock
        self.sources = sources
        self.states = states
        self.owner = owner
        self.launch_queue = launch_queue
        self.resolve = resolve
        self.plans: dict[str, PendingLaunch] = {}
        self.jobs: list[Job] = []
        self.work: queue.Queue[tuple[Job, Callable[[Job], None]]] = queue.Queue()
        self.relaunching: set[str] = set()
        # the runs whose relaunch another dashboard claimed, until its claim goes stale
        self.claimed_elsewhere: dict[str, datetime] = {}
        self.lock = threading.Lock()

    def plan(
        self,
        options: cloud.RunOptions,
        relaunches: int,
        commit_given: bool,
        branch: str = DEFAULT_BRANCH,
    ) -> dict[str, Any]:
        """The offers, the reservation and the month of a launch, which `confirm` then launches,
        and what it is queued behind if its size is busy; a refusal of `cloud.py` is the
        error. `branch` is the one whose head a launch without a commit given runs."""
        self._refuse_local(options.size)
        now = self.clock()
        lines: list[str] = []
        plan = cloud.plan_run(options, self.aws, now, lines.append, queue_ok=True)
        behind = self._queued_behind(options.size, plan.busy, now)
        reservation = cloud.run_reservation(plan.offers, options)
        # what a queued launch may reserve: the first offer is the cheapest per game, an L4,
        # which costs more per hour than a T4 and less than the other L4s
        highest = max(cloud.reserve(offer, options).usd for offer in plan.offers)
        month = cloud.month_cost(plan.ledger).usd
        plan_id = secrets.token_hex(16)
        pending = PendingLaunch(
            options,
            relaunches,
            plan.offers,
            now + PLAN_LIFETIME,
            commit_given,
            highest,
            behind,
            branch,
        )
        with self.lock:
            self.plans[plan_id] = pending
        return {
            "plan_id": plan_id,
            "expires": iso(pending.expires),
            "commit": options.commit,
            "commit_given": commit_given,
            "branch": branch,
            "size": options.size,
            "hours": options.hours,
            "loop_args": list(options.loop_args),
            "max_price_usd": options.max_price,
            "host_choice": options.instance_type,
            "relaunches": relaunches,
            "offers": [offer_json(offer) for offer in plan.offers],
            "reservation": {
                "usd": reservation.usd,
                "hours": reservation.hours,
                "max_price_usd": reservation.max_price,
                "overhead_usd_per_hour": reservation.overhead,
                "description": reservation.describe(),
            },
            "highest_reservation_usd": highest,
            "month": {
                "counted_usd": month,
                "after_usd": month + reservation.usd,
                "limit_usd": plan.limits.month_usd,
            },
            "run_limit_usd": plan.limits.run_usd,
            "queued_behind": behind,
            "lines": lines,
        }

    def _refuse_local(self, size: int) -> None:
        """Refuse a launch of `size` while a local run of the size runs, naming it."""
        local = self._local_runs(size)
        if local:
            runs_text = ", ".join(local)
            raise DashboardError(f"size {size} runs locally: {runs_text}; stop it first")

    def _local_runs(self, size: int | None) -> list[str]:
        """The local runs of `size` that run on this machine: one run per size, local or cloud."""
        return [run.run_id for run in self.sources.local_runs() if run.running and run.size == size]

    def _queued_behind(self, size: int, hosts: Sequence[cloud.Host], now: datetime) -> str | None:
        """What a launch of `size` waits for, None if nothing: the running hosts of the size, a
        relaunch of the size that is due or under way, the launches of the size queued already,
        and a queued launch of the size that has just started."""
        found = self.sources.cloud_runs()
        waiting = [
            f"the relaunch of {run.run_id}"
            for run, _, _ in self._waiting_relaunches(found)
            if run.size == size
        ]
        queued = [entry for entry in self.launch_queue.entries() if entry.get("size") == size]
        started = self.launch_queue.started().get(str(size))
        reasons = [
            *(host.describe() for host in hosts),
            *waiting,
            *([_queued_text(len(queued), size)] if queued else []),
            *(
                [f"the queued launch of size {size} started at {started}"]
                if started is not None and now < parse_iso(started) + QUEUE_START_GUARD
                else []
            ),
        ]
        return "; ".join(reasons) if reasons else None

    def confirm(self, plan_id: str) -> dict[str, Any]:
        """Launch a plan that the page showed and the operator confirmed, or queue it in the
        bucket if its size was busy."""
        with self.lock:
            pending = self.plans.pop(plan_id, None)
        now = self.clock()
        if pending is None or now > pending.expires:
            raise DashboardError("the plan is gone or expired: plan again")
        # a local run of the size may have started since the plan
        self._refuse_local(pending.options.size)
        if pending.queued_behind is not None:
            return queued_json(self.launch_queue.add(_queue_entry(pending, now)))
        options = pending.options
        description = f"launch of size {options.size} for {options.hours:g} h"
        return job_json(self.submit("launch", description, lambda job: self._launch(job, pending)))

    def cancel(self, queue_id: str) -> dict[str, Any]:
        """Take a queued launch out of the bucket's queue."""
        removed = self.launch_queue.remove(queue_id)
        if removed is None:
            raise DashboardError(f"launch {queue_id} is not queued: it started or was cancelled")
        return queued_json(removed)

    def _launch(self, job: Job, pending: PendingLaunch) -> None:
        options = pending.options
        self._refuse_local(options.size)
        now = self.clock()
        plan = cloud.plan_run(options, self.aws, now, job.lines.append)
        offers = approved(plan.offers, pending.offers)
        if not offers:
            raise DashboardError("the offers shown are gone or dearer now: plan again")
        cloud.start(options, self.aws, now, replace(plan, offers=offers), job.lines.append)
        job.run_id = cloud.host_run_id(now, options.size, options.commit)
        self._started(job.run_id, options)

    def jobs_view(self) -> dict[str, Any]:
        """The launches of the bucket's queue, oldest first, then this dashboard's jobs, newest
        first; a queue that cannot be read is the view's `queue_error`."""
        try:
            waiting, error = [queued_json(e) for e in self.launch_queue.entries()], None
        except cloud.CloudError as failure:
            waiting, error = [], str(failure)
        with self.lock:
            jobs = [job_json(job) for job in reversed(self.jobs)]
        return {"jobs": [*waiting, *jobs], "queue_error": error}

    def submit(
        self, kind: str, description: str, action: Callable[[Job], None], size: int | None = None
    ) -> Job:
        """Queue `action` as a job for the worker, which runs the jobs one at a time; a job of a
        `size` is refused while one of its kind and size is queued or running."""
        job = Job(secrets.token_hex(8), kind, description, size=size)
        with self.lock:
            if size is not None and any(
                j.kind == kind and j.size == size and j.state in ACTIVE for j in self.jobs
            ):
                raise DashboardError(f"a {kind} job of size {size} is queued or running already")
            self.jobs.append(job)
        self.work.put((job, action))
        return job

    def work_once(self, timeout: float | None = None) -> bool:
        """Run the next job; False if none came within `timeout`."""
        try:
            job, action = self.work.get(timeout=timeout)
        except queue.Empty:
            return False
        run_job(job, lambda: action(job))
        return True

    def watch(self) -> None:
        """Queue the relaunch of every reclaimed run whose relaunches are not used up and whose
        host is gone, and whose next try is due; not one that the operator stopped or launched
        again by hand (a later run of the same size and commit). Then settle every run whose
        end is final in the ledger, with its cost as the page shows it, and start the oldest
        queued launch of a size that is free; a queue that fails leaves the rest done."""
        now = self.clock()
        found = self.sources.cloud_runs()
        waiting = self._waiting_relaunches(found)
        for run, entry, settings in waiting:
            if run.run_id in self.relaunching or not self._relaunch_due(run, settings, now):
                continue
            if self._local_runs(run.size):
                # the relaunch waits until the local run of its size has ended
                continue
            region = str(entry.get("region"))
            if self.sources.host(region, run.run_id) is not None:
                continue
            with self.lock:
                self.relaunching.add(run.run_id)
            description = f"relaunch of {run.run_id}"
            self.submit("relaunch", description, self._relaunch_action(run))
        self._settle(found, now)
        try:
            self._start_queued(found, {run.size for run, _, _ in waiting}, now)
        except cloud.CloudError as error:
            print(f"the queued launches cannot be started: {error}", file=sys.stderr, flush=True)

    def _waiting_relaunches(
        self, found: list[tuple[runs.Run, dict[str, Any]]]
    ) -> list[tuple[runs.Run, dict[str, Any], dict[str, Any]]]:
        """The runs that wait for a relaunch or whose relaunch is under way here, with their
        entries and states: reclaimed, with relaunches left, not stopped, relaunched, given up
        or launched again by hand, whenever their next try is."""
        waiting = []
        for run, entry in found:
            settings = self.states.get(run.run_id)
            failed = set(settings.get("failed_runs", []))
            pending = _relaunch_pending(run, settings) and not _followed(run, entry, found, failed)
            if pending or run.run_id in self.relaunching:
                waiting.append((run, entry, settings))
        return waiting

    def _start_queued(
        self,
        found: list[tuple[runs.Run, dict[str, Any]]],
        relaunching: set[int | None],
        now: datetime,
    ) -> None:
        """Start the oldest queued launch of a size whose runs have ended, whose relaunches are
        done, whose last queued start is older than `QUEUE_START_GUARD` and on which no host
        runs. Its entry leaves the queue first, conditionally, so that one dashboard starts it;
        one whose commit cannot be resolved stays queued. An entry is taken only while this
        dashboard runs no other job, so that its start begins at once, within the guard."""
        read = self.launch_queue.read()
        heads: dict[Any, dict[str, Any]] = {}
        for entry in read["entries"]:
            heads.setdefault(entry.get("size"), entry)
        for size, entry in heads.items():
            if self._busy():
                return
            if size in relaunching or any(r.size == size and r.running for r, _ in found):
                continue
            if self._local_runs(size):
                continue
            last = read["started"].get(str(size))
            if last is not None and now < parse_iso(last) + QUEUE_START_GUARD:
                continue
            try:
                if self._size_hosts(size):
                    continue
                commit = self._queued_commit(entry)
            except (cloud.CloudError, DashboardError):
                # no host listing or no answer of GitHub: it is tried again on the next pass
                continue
            taken = self.launch_queue.take(str(entry.get("queue_id")), now, QUEUE_START_GUARD)
            if taken is not None:
                self.submit("launch", _queued_description(taken), self._queued(taken, commit))

    def _busy(self) -> bool:
        """Whether a job of this dashboard is queued or running."""
        with self.lock:
            return any(job.state in ACTIVE for job in self.jobs)

    def _queued(self, entry: dict[str, Any], commit: str) -> Callable[[Job], None]:
        return lambda job: self._launch_queued(job, entry, commit)

    def _queued_commit(self, entry: dict[str, Any]) -> str:
        """The commit of a queued launch: the one planned if it was given, else the head of its
        branch as GitHub has it now."""
        if entry.get("commit_given"):
            return str(entry.get("commit"))
        return self.resolve(_entry_branch(entry))

    def _size_hosts(self, size: Any) -> list[cloud.Host]:
        """The hosts that run for `size` now, asked of every region, not of the cache."""
        if not isinstance(size, int):
            return []
        regions = cloud.enabled_regions(self.aws, self.stack)
        return cloud.same_size(cloud.running_hosts(self.aws, regions), size)

    def _launch_queued(self, job: Job, entry: dict[str, Any], commit: str) -> None:
        """Plan a launch taken from the queue again and start it, if it fits the limits now and,
        without a spot bid, on the offers that reserve at most the highest reservation confirmed;
        with a bid, the plan has only offers at or below it, and they start at their price now."""
        options = _queued_options(self.stack, entry, commit)
        reserved = entry.get("reserved_usd")
        confirmed = float(reserved) if _is_number(reserved) else None
        if confirmed is None:
            raise DashboardError("the queued launch has no confirmed reservation")
        job.lines.append(f"queued at {entry.get('queued_at')}, commit {commit}")
        now = self.clock()
        plan = cloud.plan_run(options, self.aws, now, job.lines.append)
        if options.max_price is None:
            plan = replace(plan, offers=_confirmed_offers(plan.offers, options, confirmed))
        cloud.start(options, self.aws, now, plan, job.lines.append)
        job.run_id = cloud.host_run_id(now, options.size, options.commit)
        self._started(job.run_id, options)

    def _started(self, run_id: str, options: cloud.RunOptions) -> None:
        """The state of a new run. A group's relaunches are in its ledger entry only: a dashboard
        from before 0.8.7, which knows no groups, would start a second host for a state's."""
        if not options.relaunches:
            self.states.update(run_id, relaunches=0, used=0)

    def _settle(self, found: list[tuple[runs.Run, dict[str, Any]]], now: datetime) -> None:
        """Settle each run whose end is final and that is not settled yet, with its cost. A run
        that no dashboard settles counts its reservation, which is the safe side. The group of
        a run is deleted first, in case its last host could not end it: a settled run must not
        get another host. Its hosts that never got to the log count too, by AWS's record."""
        bucket = self.sources.bucket()
        for run, entry in found:
            if not run.final or run.settled or run.cost_usd is None:
                continue
            cost: float | None = run.cost_usd
            if run.group is not None:
                try:
                    cloud.delete_group(self.aws, str(run.region), run.group)
                    started = cloud.started_hosts(self.aws, str(run.region), run.group)
                except cloud.CloudError as error:
                    problem = f"the group of {run.run_id} cannot be deleted: {error}"
                    print(problem, file=sys.stderr, flush=True)
                    continue
                cost = runs.cost_of_hosts(run, started)
            if cost is None:
                continue
            key = cloud.ledger_key(runs.launched_at(entry))
            settled = cloud.settlement(run.run_id, cost, now)
            cloud.settle(self.aws, bucket.name, bucket.region, key, settled)

    def _relaunch_due(self, run: runs.Run, settings: dict[str, Any], now: datetime) -> bool:
        """Whether the next try of a waiting relaunch is due here: not while another dashboard
        holds its claim."""
        claimed_until = self.claimed_elsewhere.get(run.run_id)
        if claimed_until is not None and now <= claimed_until:
            return False
        next_try = settings.get("next_try")
        return next_try is None or now >= parse_iso(next_try)

    def _relaunch_action(self, run: runs.Run) -> Callable[[Job], None]:
        return lambda job: self._relaunch(job, run)

    def _relaunch(self, job: Job, run: runs.Run) -> None:
        try:
            self._try_relaunch(job, run)
        finally:
            with self.lock:
                self.relaunching.discard(run.run_id)

    def _try_relaunch(self, job: Job, run: runs.Run) -> None:
        """Launch a reclaimed run again for what its chain left to do, if this dashboard holds
        the claim of its relaunch; a failure counts as a try, that of the state read and the
        claim included, and after `RELAUNCH_TRIES` of them the dashboard gives up. A relaunch
        that another dashboard claimed ends without a try, and so does one with nothing left
        to do, for good."""
        now = self.clock()
        try:
            settings = self.states.get(run.run_id)
            self._claim(job, run, now)
            options = self._relaunch_options(run)
            reclaimed = (run.zone, run.instance_type)
            plan = cloud.plan_run(options, self.aws, now, job.lines.append, reclaimed=reclaimed)
            cloud.start_host(options, self.aws, now, plan, job.lines.append)
        except ClaimedElsewhere:
            raise
        except NothingLeft as reason:
            job.lines.append(f"not relaunched: {reason}")
            self.states.update(run.run_id, gave_up=True, last_error=str(reason), next_try=None)
            return
        except Exception as error:
            # any failure is a try, so that none retries forever
            known = isinstance(error, KNOWN_ERRORS)
            message = str(error) if known else f"{type(error).__name__}: {error}"
            job.lines.append(f"relaunch failed: {message}")
            retry = self.clock() + RELAUNCH_RETRY
            attempt = _attempt(run, now)
            self.states.change(
                run.run_id, lambda state: _failed_try(state, message, attempt, retry)
            )
            raise
        job.run_id = cloud.host_run_id(now, options.size, options.commit)
        self.states.update(run.run_id, relaunched_as=job.run_id, next_try=None)
        allowed, used = settings.get("relaunches", 0), settings.get("used", 0) + 1
        self.states.update(job.run_id, relaunches=allowed, used=used, parent=run.run_id)

    def _claim(self, job: Job, run: runs.Run, now: datetime) -> None:
        """Claim the relaunch of `run` for this dashboard, or refresh its claim; if another
        dashboard holds it, it is not tried again here until that claim goes stale."""
        bucket = self.sources.bucket()
        claim = cloud.claim_relaunch(
            self.aws, bucket.name, bucket.region, run.run_id, self.owner, now, CLAIM_STALE
        )
        with self.lock:
            if claim.dashboard == self.owner:
                self.claimed_elsewhere.pop(run.run_id, None)
                return
            self.claimed_elsewhere[run.run_id] = (claim.tried_at or now) + CLAIM_STALE
        claimed = (
            f"the relaunch of {run.run_id} is claimed by another dashboard ({claim.dashboard})"
        )
        job.lines.append(claimed)
        raise ClaimedElsewhere(claimed)

    def _relaunch_options(self, run: runs.Run) -> cloud.RunOptions:
        """The options of a run's ledger entry, its commit and loop arguments, with the hours and
        promotions that its chain has left and the latest spot bid that the operator gave it, if
        any; `NothingLeft` if the hours or promotions are used up."""
        chain = self._chain(run)
        first = chain[-1]
        if run.commit is None or run.size is None or first.hours is None:
            raise DashboardError(f"the ledger entry of {run.run_id} has no commit or hours")
        cloud.host_loop_options(run.loop_args)
        wanted = cloud.host_loop_options(first.loop_args).promotions
        promotions = wanted - sum(each.promotions for each in chain)
        if promotions <= 0:
            raise NothingLeft(f"the {wanted} promotions of its first launch are done")
        used = sum(each.elapsed_seconds or 0 for each in chain) / 3600
        # rounded down to a hundredth, so that a chain never gets more than its hours
        hours = max(math.floor((first.hours - used) * 100) / 100, 0.0)
        if hours < RELAUNCH_MIN_HOURS:
            of = f"the {first.hours:g} h of its first launch"
            raise NothingLeft(f"{hours:.2f} h are left of {of}")
        return replace(
            self.stack,
            commit=run.commit,
            hours=hours,
            loop_args=loop.with_promotions(run.loop_args, promotions),
            size=run.size,
            max_price=next((each.bid for each in chain if each.bid is not None), None),
            instance_type=run.host_choice,
        )

    def _chain(self, run: runs.Run) -> list[runs.Run]:
        """`run` and the runs whose reclaims led to it, latest first, as far as the ledgers have
        them: each is the `parent` in the state of the one before."""
        known = {found.run_id: found for found, _ in self.sources.cloud_runs()}
        chain = [known.pop(run.run_id, run)]
        # a run leaves `known` as it joins the chain, so that no loop of parents goes on forever
        while parent := known.pop(str(self.states.get(chain[-1].run_id).get("parent")), None):
            chain.append(parent)
        return chain


def _relaunch_pending(run: runs.Run, settings: dict[str, Any]) -> bool:
    """Whether a run waits for a relaunch: reclaimed, with relaunches left, and not relaunched,
    given up or stopped."""
    if run.outcome != runs.RECLAIMED:
        return False
    if settings.get("relaunches", 0) <= settings.get("used", 0):
        return False
    return not any(settings.get(key) for key in ("relaunched_as", "gave_up", "stop_requested_at"))


def _entry_branch(entry: dict[str, Any]) -> str:
    """The branch of a queued launch; master for an entry queued before entries had one."""
    branch = entry.get("branch")
    return branch if isinstance(branch, str) and branch else DEFAULT_BRANCH


def _is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _confirmed_offers(
    offers: Sequence[cloud.Offer], options: cloud.RunOptions, confirmed: float
) -> tuple[cloud.Offer, ...]:
    """The offers of a queued launch without a spot bid whose reservation is at most the highest
    one confirmed; a refusal if there is none."""
    kept = within_reservation(offers, options, confirmed)
    if not kept:
        usd = cloud.reserve(offers[0], options).usd
        above = f"the reservation at the start, {usd:.2f} USD, is above the highest one confirmed"
        raise DashboardError(f"{above}, {confirmed:.2f} USD: plan again")
    return kept


def _queued_options(
    stack: cloud.RunOptions, entry: dict[str, Any], commit: str
) -> cloud.RunOptions:
    """The options of a queued launch, refused if its entry is not one a dashboard wrote."""
    size, hours, loop_args = entry.get("size"), entry.get("hours"), entry.get("loop_args")
    bid = entry.get("max_price_usd")
    if (
        not isinstance(size, int)
        or not isinstance(hours, int | float)
        or not isinstance(loop_args, list)
        or not all(isinstance(arg, str) for arg in loop_args)
    ):
        raise DashboardError("the queued launch has no size, hours or loop arguments")
    if bid is not None and (not _is_number(bid) or cloud.spot_bid(float(bid)) != bid):
        raise DashboardError(f"the queued launch has no valid spot bid: {bid!r}")
    choice = entry.get("host_choice")
    if choice is not None and choice not in HOST_CHOICES:
        raise DashboardError(f"the queued launch has no valid host choice: {choice!r}")
    cloud.host_loop_options(loop_args)
    return replace(
        stack,
        commit=commit,
        hours=float(hours),
        loop_args=tuple(loop_args),
        size=size,
        max_price=None if bid is None else float(bid),
        instance_type=choice,
        relaunches=int(entry.get("relaunches", 0)),
    )


def _failed_try(
    state: dict[str, Any], message: str, attempt: list[str], retry: datetime
) -> dict[str, Any]:
    """The changes of a run's state after a failed try of its relaunch: one try more, and the
    next at `retry` unless it was the last."""
    tries = state.get("tries", 0) + 1
    gave_up = tries >= RELAUNCH_TRIES
    return {
        "tries": tries,
        "last_error": message,
        "gave_up": gave_up,
        "next_try": None if gave_up else iso(retry),
        "failed_runs": [*state.get("failed_runs", []), *attempt],
    }


def _attempt(run: runs.Run, now: datetime) -> list[str]:
    """The run id of a relaunch of `run` tried at `now`, whose failure can leave its ledger
    entry; none without a size and commit, as such a try fails before it writes the ledger."""
    if run.size is None or run.commit is None:
        return []
    return [cloud.host_run_id(now, run.size, run.commit)]


def _followed(
    run: runs.Run,
    entry: dict[str, Any],
    found: list[tuple[runs.Run, dict[str, Any]]],
    failed: set[str],
) -> bool:
    """Whether a later ledger entry has the size and commit of `run`'s, other than the entries
    of `run`'s own failed relaunches."""
    started = runs.launched_at(entry)
    return any(
        (other.size, other.commit) == (run.size, run.commit)
        and other.run_id not in failed
        and runs.launched_at(later) > started
        for other, later in found
    )
