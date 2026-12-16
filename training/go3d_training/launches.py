"""The launches and relaunches of the training dashboard, through `cloud.py`.

A launch is planned first: `plan_run` checks the running hosts, generation 0, the offers and
the limits, and the page shows the offers and the reservation. A confirmed plan is planned again
and launched on the offers shown at the same or a lower price only. A reclaimed run, one whose
log has the spot interruption line, is relaunched with the commit, hours and loop arguments of
its ledger entry while its chain has relaunches left; without capacity it is tried again every
`RELAUNCH_RETRY`, `RELAUNCH_TRIES` times at most. Before anything is spent, the relaunch is
claimed in the bucket for this dashboard, so that two dashboards on one bucket relaunch a run
once; the claim's holder refreshes it on every try, and a claim not refreshed for `CLAIM_STALE`
is taken over by the next dashboard that finds the run due. A run that ended is settled in the
ledger with its cost, once. Launches and relaunches run one at a time, in the order they were
queued, by `work_once`.
"""

import math
import queue
import secrets
import threading
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from go3d_training import cloud, runs
from go3d_training.sources import DashboardError, RunSources, RunStates, iso, parse_iso

# a plan that is not confirmed within this time is planned again
PLAN_LIFETIME = timedelta(minutes=10)
RELAUNCH_RETRY = timedelta(minutes=20)
RELAUNCH_TRIES = 9
# a relaunch claim that its holder did not refresh for this long, two tries, is taken over
CLAIM_STALE = 2 * RELAUNCH_RETRY
MAX_RELAUNCHES = 20


# the states of a job
QUEUED, RUNNING, DONE, FAILED, STOPPED = "queued", "running", "done", "failed", "stopped"
ACTIVE = (QUEUED, RUNNING)
# the errors a job reports by their message alone; any other is a bug, reported with its type
KNOWN_ERRORS: tuple[type[Exception], ...] = (cloud.CloudError, DashboardError, OSError)


@dataclass
class Job:
    """A launch or a relaunch in the worker thread, with the lines `cloud.py` reports."""

    job_id: str
    kind: str
    description: str
    state: str = QUEUED
    lines: list[str] = field(default_factory=list)
    run_id: str | None = None
    error: str | None = None


class Stopped(Exception):
    """A job that was stopped before it ended."""


class ClaimedElsewhere(DashboardError):
    """A relaunch whose claim another dashboard holds: it ends without a try."""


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
    """A plan shown to the page, launched when the page confirms it."""

    options: cloud.RunOptions
    relaunches: int
    offers: tuple[cloud.Offer, ...]
    expires: datetime


def offer_json(offer: cloud.Offer) -> dict[str, Any]:
    return {
        "region": offer.region,
        "zone": offer.zone,
        "instance_type": offer.spec.name,
        "price_usd": offer.price,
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


def job_json(job: Job) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "kind": job.kind,
        "description": job.description,
        "state": job.state,
        "lines": list(job.lines),
        "run_id": job.run_id,
        "error": job.error,
    }


class Launches:
    """The plans shown to the page, the launches and relaunches queued, and the watcher.
    `owner` names this dashboard in the relaunch claims it makes."""

    def __init__(
        self,
        stack: cloud.RunOptions,
        aws: cloud.Aws,
        sources: RunSources,
        states: RunStates,
        owner: str,
    ) -> None:
        self.stack = stack
        self.aws = aws
        self.clock = sources.clock
        self.sources = sources
        self.states = states
        self.owner = owner
        self.plans: dict[str, PendingLaunch] = {}
        self.jobs: list[Job] = []
        self.work: queue.Queue[tuple[Job, Callable[[Job], None]]] = queue.Queue()
        self.relaunching: set[str] = set()
        # the runs whose relaunch another dashboard claimed, until its claim goes stale
        self.claimed_elsewhere: dict[str, datetime] = {}
        self.lock = threading.Lock()

    def plan(self, options: cloud.RunOptions, relaunches: int) -> dict[str, Any]:
        """The offers, the reservation and the month of a launch, which `confirm` then launches;
        a refusal of `cloud.py` is the error."""
        now = self.clock()
        lines: list[str] = []
        plan = cloud.plan_run(options, self.aws, now, lines.append)
        reservation = cloud.reserve(plan.offers[0], options)
        month = cloud.month_cost(plan.ledger).usd
        plan_id = secrets.token_hex(16)
        pending = PendingLaunch(options, relaunches, plan.offers, now + PLAN_LIFETIME)
        with self.lock:
            self.plans[plan_id] = pending
        return {
            "plan_id": plan_id,
            "expires": iso(pending.expires),
            "commit": options.commit,
            "hours": options.hours,
            "loop_args": list(options.loop_args),
            "relaunches": relaunches,
            "offers": [offer_json(offer) for offer in plan.offers],
            "reservation": {
                "usd": reservation.usd,
                "hours": reservation.hours,
                "max_price_usd": reservation.max_price,
                "overhead_usd_per_hour": reservation.overhead,
                "description": reservation.describe(),
            },
            "month": {
                "counted_usd": month,
                "after_usd": month + reservation.usd,
                "limit_usd": plan.limits.month_usd,
            },
            "run_limit_usd": plan.limits.run_usd,
            "lines": lines,
        }

    def confirm(self, plan_id: str) -> dict[str, Any]:
        """Queue the launch of a plan that the page showed and the operator confirmed."""
        with self.lock:
            pending = self.plans.pop(plan_id, None)
        if pending is None or self.clock() > pending.expires:
            raise DashboardError("the plan is gone or expired: plan again")
        options = pending.options
        description = f"launch of size {options.size} for {options.hours:g} h"
        return job_json(self._submit("launch", description, lambda job: self._launch(job, pending)))

    def _launch(self, job: Job, pending: PendingLaunch) -> None:
        options = pending.options
        now = self.clock()
        plan = cloud.plan_run(options, self.aws, now, job.lines.append)
        offers = approved(plan.offers, pending.offers)
        if not offers:
            raise DashboardError("the offers shown are gone or dearer now: plan again")
        cloud.start_host(options, self.aws, now, replace(plan, offers=offers), job.lines.append)
        job.run_id = cloud.host_run_id(now, options.size, options.commit)
        self.states.update(job.run_id, relaunches=pending.relaunches, used=0)

    def jobs_view(self) -> dict[str, Any]:
        with self.lock:
            return {"jobs": [job_json(job) for job in reversed(self.jobs)]}

    def _submit(self, kind: str, description: str, action: Callable[[Job], None]) -> Job:
        job = Job(secrets.token_hex(8), kind, description)
        with self.lock:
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
        again by hand (a later run of the same size and commit). Then settle every run whose end
        is final in the ledger, with its cost as the page shows it."""
        now = self.clock()
        found = self.sources.cloud_runs()
        for run, entry in found:
            settings = self.states.get(run.run_id)
            failed = set(settings.get("failed_runs", []))
            if not self._relaunch_due(run, settings, now) or _followed(run, entry, found, failed):
                continue
            region = str(entry.get("region"))
            if self.sources.host(region, run.run_id) is not None:
                continue
            with self.lock:
                self.relaunching.add(run.run_id)
            description = f"relaunch of {run.run_id}"
            self._submit("relaunch", description, self._relaunch_action(run))
        self._settle(found, now)

    def _settle(self, found: list[tuple[runs.Run, dict[str, Any]]], now: datetime) -> None:
        """Settle each run whose end is final and that is not settled yet, with its cost. A run
        that no dashboard settles counts its reservation, which is the safe side."""
        bucket = self.sources.bucket()
        for run, entry in found:
            if not run.final or run.settled or run.cost_usd is None:
                continue
            key = cloud.ledger_key(runs.launched_at(entry))
            settled = cloud.settlement(run.run_id, run.cost_usd, now)
            cloud.settle(self.aws, bucket.name, bucket.region, key, settled)

    def _relaunch_due(self, run: runs.Run, settings: dict[str, Any], now: datetime) -> bool:
        if run.outcome != runs.RECLAIMED or run.run_id in self.relaunching:
            return False
        claimed_until = self.claimed_elsewhere.get(run.run_id)
        if claimed_until is not None and now <= claimed_until:
            return False
        if settings.get("relaunches", 0) <= settings.get("used", 0):
            return False
        if any(settings.get(key) for key in ("relaunched_as", "gave_up", "stop_requested_at")):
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
        """Launch a reclaimed run again as its ledger entry launched it, if this dashboard holds
        the claim of its relaunch; a failure counts as a try, that of the state read and the
        claim included, and after `RELAUNCH_TRIES` of them the dashboard gives up. A relaunch
        that another dashboard claimed ends without a try."""
        now = self.clock()
        try:
            settings = self.states.get(run.run_id)
            self._claim(job, run, now)
            options = self._relaunch_options(run)
            plan = cloud.plan_run(options, self.aws, now, job.lines.append)
            cloud.start_host(options, self.aws, now, plan, job.lines.append)
        except ClaimedElsewhere:
            raise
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
        """The options of a run's ledger entry: its commit, hours and loop arguments."""
        if run.commit is None or run.size is None or run.hours is None:
            raise DashboardError(f"the ledger entry of {run.run_id} has no commit or hours")
        cloud.host_loop_options(run.loop_args)
        return replace(
            self.stack,
            commit=run.commit,
            hours=run.hours,
            loop_args=run.loop_args,
            size=run.size,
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
