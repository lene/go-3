"""The training runs that the dashboard shows, from what the hosts, `cloud-run` and the loop write.

A cloud run is a ledger entry of `cloud-run` (`training/ledger/<yyyy-mm>.jsonl`) with the line
that settled it, if any, the log its host uploads (`training/logs/<run id>.log`, written by
`cloud_bootstrap.sh` and the loop) and the state of its instance; a local run is the run log of
a `promotion-loop` on this machine (`runs/<run id>.log`) and whether its process runs.
Everything here is pure: the dashboard reads the sources and hands their text in.
"""

import json
import re
import shlex
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from go3d_training import gpu
from go3d_training.cloud import (
    ACTIVE_STATES,
    DEFAULT_PRICE_FACTOR,
    OVERHEAD_USD_PER_HOUR,
    TERMINATE_GRACE,
    bookings,
    is_settlement,
    max_price,
    valid_settlement,
)
from go3d_training.common import DEFAULT_EPOCHS, RECIPES, Recipe
from go3d_training.loop import (
    EXCEEDED_REJECTIONS,
    LOCAL_LABEL,
    LOG_TIME,
    PROGRAM,
    RUN_ID,
    RUN_ID_TIME,
    STALLED,
    run_size,
)

CLOUD = "cloud"
LOCAL = "local"

BOOTING = "booting"
RUNNING = "running"
# a run of a group between two hosts, or before its first one
WAITING = "waiting"
DONE = "done"
STOPPED = "stopped"
# the host state of a run whose region could not be asked
UNKNOWN_HOST = "unknown"
RECLAIMED = "reclaimed"
FAILED = "failed"
DEADLINE = "deadline"
# a host's end line that names no cause by itself: the lines before it tell which
INTERRUPTED = "interrupted"
ENDED = (DONE, STOPPED, RECLAIMED, FAILED, DEADLINE, EXCEEDED_REJECTIONS, STALLED)

GAMES = "games"
EPOCHS = "epochs"

LINE_TIME = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
HOST_LINE = re.compile(rf"({LINE_TIME}) go3d-training: (.*)")
# the first line of a host
HOST_START = re.compile(r"run \S+ of commit .*")
# what a host of a group costs before its first line and after its last uploaded one
HOST_MARGIN = timedelta(minutes=10)
# the time in front of a line of the loop or of its steps; the logs before it have none
TIMED_LINE = re.compile(rf"({LINE_TIME}) (?:{gpu.FIELD.pattern} )?(.*)")
# the cause of the end of a host, the last line of its log (cloud_bootstrap.sh)
HOST_ENDS = (
    ("done: ", DONE),
    ("stopped: ", STOPPED),
    ("failed: ", FAILED),
    ("deadline: it passed before the run started", DEADLINE),
    ("interrupted: ", INTERRUPTED),
)
SPOT_INTERRUPTION = "spot interruption: "
STOP_REQUESTED = "stop requested: "
DEADLINE_WARNING = "deadline: the run is still going"
# a host whose log went up this close to its deadline ran until it; it uploads every 5 minutes
DEADLINE_WINDOW = timedelta(minutes=10)
# a host is looked up until this long after its deadline; its schedule has terminated it then
HOST_LOOKUP_MARGIN = TERMINATE_GRACE + timedelta(minutes=10)

LOOP_START = re.compile(rf"{PROGRAM}: pid (\d+) started at (\S+): (.*)")
LOOP_STEP = re.compile(
    rf"{PROGRAM}: (self-play of generation \d+, batch \d+|training of candidate \d+"
    r"|match of candidate \d+, attempt \d+|publish of generation \d+ to \S+"
    r"|bot series of generation \d+ against \S+"
    r"|test match of candidate \d+-\d+ against generation \d+): (.*)"
)
LOOP_TOOK = re.compile(rf"{PROGRAM}: (.+) took \d+ s")
LOOP_ENDS = (
    (re.compile(rf"{PROGRAM}: \d+ promoted, generation \d+ is the latest"), DONE),
    # also as the error that a loop before 0.7.116 ended with
    (
        re.compile(rf"{PROGRAM}: ({EXCEEDED_REJECTIONS}|error): candidate \d+ was rejected \d+ "),
        EXCEEDED_REJECTIONS,
    ),
    (re.compile(rf"{PROGRAM}: {STALLED}: "), STALLED),
    (re.compile(rf"{PROGRAM}: error: "), FAILED),
    (re.compile(rf"{PROGRAM}: stopped by (TERM|Ctrl-C)"), STOPPED),
)
# the progress lines of the JVM steps (Parallel.games, SelfPlay.run) and of training
PLAYED = re.compile(r"(\d+) of (\d+) games played")
RESUMED = re.compile(r"playing (\d+) of (\d+) games, (\d+) recorded already")
EPOCH = re.compile(r"^epoch (\d+): policy loss")
MATCH_RESULT = re.compile(r"candidate won \d+ of \d+ games.*")
# the line of a match (MatchOutcome in Match.scala) whose candidate is promoted
PROMOTED = re.compile(r"promoted with more than \d+ wins: ")
GAMES_OPTION = re.compile(r"--games (\d+)")
SIZE_OPTION = re.compile(r"--size (\d+)")


@dataclass(frozen=True)
class Progress:
    done: int
    total: int
    unit: str


@dataclass(frozen=True)
class StepProgress:
    """What the lines of a step tell of its progress so far."""

    total: int | None = None
    recorded: int = 0
    played: int | None = None
    of: int | None = None
    epoch: int | None = None
    epochs: int = DEFAULT_EPOCHS

    def progress(self, description: str) -> Progress | None:
        if description.startswith("training"):
            return Progress(self.epoch or 0, self.epochs, EPOCHS)
        if self.total is None:
            return None
        if self.played is None or self.of is None:
            return Progress(self.recorded, self.total, GAMES)
        # the games of the run are those that an earlier run of the step left unplayed
        return Progress(self.total - self.of + self.played, self.total, GAMES)


@dataclass(frozen=True)
class LogSummary:
    """What a run log says: the step it is at, the progress of that step and how it ended."""

    stage: str | None = None
    progress: Progress | None = None
    # when the current step began, if its line has a time
    stage_started: datetime | None = None
    host_end: str | None = None
    loop_end: str | None = None
    end_line: str | None = None
    spot_interruption: bool = False
    stop_requested: bool = False
    deadline_warning: bool = False
    last_time: datetime | None = None
    pid: int | None = None
    started: datetime | None = None
    loop_args: str | None = None
    match_result: str | None = None
    promotions: int = 0
    # the hosts that wrote the log, one after the other
    hosts: int = 0
    # how long the hosts before the last one ran, and the first and latest line of the last one:
    # the latest with a time, which a log says no more by
    earlier_seconds: float = 0.0
    host_started: datetime | None = None
    latest: datetime | None = field(default=None, compare=False)

    def host_seconds(self, until: datetime | None = None) -> float:
        """How long the hosts ran by their lines, the last one up to `until` if it still runs."""
        end = until or self.latest
        if self.host_started is None or end is None:
            return self.earlier_seconds
        return self.earlier_seconds + max((end - self.host_started).total_seconds(), 0.0)


def _time(text: str) -> datetime | None:
    try:
        return datetime.strptime(text, LOG_TIME).replace(tzinfo=UTC)
    except ValueError:
        return None


def _split(args: str) -> tuple[str, ...]:
    """The loop's arguments, as shlex.join wrote them; a broken quote splits at spaces."""
    try:
        return tuple(shlex.split(args))
    except ValueError:
        return tuple(args.split())


def summarize(text: str) -> LogSummary:
    """The summary of a host log or a local run log, its lines with or without the time in
    front."""
    summary: dict[str, Any] = {}
    step: tuple[str, StepProgress] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        host = HOST_LINE.fullmatch(line)
        if host:
            at, message = _time(host.group(1)), host.group(2)
            if HOST_START.fullmatch(message):
                _new_host(summary, at)
                step = None
            summary["latest"] = at
            _host_line(summary, at, message)
            continue
        timed = TIMED_LINE.fullmatch(line)
        at = _time(timed.group(1)) if timed else None
        summary["latest"] = at or summary.get("latest")
        step = _loop_line(summary, timed.group(2) if timed else line, step, at)
    if step is not None:
        description, progress = step
        summary["stage"] = description
        summary["progress"] = progress.progress(description)
    return LogSummary(**summary)


# what a log says of its last host only
OF_ONE_HOST = (
    "host_end",
    "loop_end",
    "end_line",
    "spot_interruption",
    "stop_requested",
    "deadline_warning",
    "stage_started",
)


def _new_host(summary: dict[str, Any], at: datetime | None) -> None:
    """Counts a host that starts, and drops how the one before it ended."""
    earlier = LogSummary(**summary)
    summary["hosts"] = earlier.hosts + 1
    summary["earlier_seconds"] = earlier.host_seconds()
    summary["host_started"] = at
    for name in OF_ONE_HOST:
        summary.pop(name, None)


def _host_line(summary: dict[str, Any], at: datetime | None, message: str) -> None:
    summary["last_time"] = at
    if message.startswith(SPOT_INTERRUPTION):
        summary["spot_interruption"] = True
    elif message.startswith(STOP_REQUESTED):
        summary["stop_requested"] = True
    elif message.startswith(DEADLINE_WARNING):
        summary["deadline_warning"] = True
    for prefix, end in HOST_ENDS:
        if message.startswith(prefix):
            if end == FAILED and summary.get("loop_end") in (EXCEEDED_REJECTIONS, STALLED):
                # the host failed because the loop gave up, whose line tells more
                summary["host_end"] = summary["loop_end"]
            else:
                summary["host_end"], summary["end_line"] = end, message


def _loop_line(
    summary: dict[str, Any],
    line: str,
    step: tuple[str, StepProgress] | None,
    at: datetime | None = None,
) -> tuple[str, StepProgress] | None:
    """Takes one line that is not the host's, with its time if it has one; returns the step the
    log is at after it."""
    start = LOOP_START.fullmatch(line)
    if start:
        summary["pid"], summary["started"] = int(start.group(1)), _time(start.group(2))
        summary["loop_args"] = start.group(3)
        return step
    for pattern, end in LOOP_ENDS:
        if pattern.match(line):
            summary["loop_end"] = end
            summary.setdefault("end_line", line)
            return step
    started = LOOP_STEP.fullmatch(line)
    if started:
        summary["stage_started"] = at
        games = GAMES_OPTION.search(started.group(2))
        size = SIZE_OPTION.search(started.group(2))
        recipe = RECIPES.get(int(size.group(1)), Recipe()) if size else Recipe()
        return started.group(1), StepProgress(
            total=int(games.group(1)) if games else None, epochs=recipe.epochs
        )
    if step is None or LOOP_TOOK.fullmatch(line):
        return step
    return step[0], _progress_line(summary, line, step[1])


def _progress_line(summary: dict[str, Any], line: str, progress: StepProgress) -> StepProgress:
    resumed = RESUMED.search(line)
    if resumed:
        return StepProgress(int(resumed.group(2)), int(resumed.group(3)))
    played = PLAYED.search(line)
    if played:
        done, of = int(played.group(1)), int(played.group(2))
        return StepProgress(progress.total, progress.recorded, done, of, progress.epoch)
    epoch = EPOCH.match(line)
    if epoch:
        return StepProgress(epoch=int(epoch.group(1)), epochs=progress.epochs)
    result = MATCH_RESULT.search(line)
    if result:
        summary["match_result"] = result.group(0)
    if PROMOTED.match(line):
        summary["promotions"] = summary.get("promotions", 0) + 1
    return progress


def tail(text: str, lines: int) -> list[str]:
    """The last `lines` lines of a log."""
    return text.splitlines()[-lines:]


@dataclass(frozen=True)
class Run:
    """A run as the dashboard shows it; the fields of one kind are None for the other."""

    run_id: str
    kind: str
    size: int | None
    outcome: str
    stage: str | None
    progress: Progress | None
    started: datetime | None
    ended: datetime | None
    elapsed_seconds: float | None
    # when the current step began, if the log's line for it has a time
    stage_started: datetime | None = None
    end_line: str | None = None
    match_result: str | None = None
    cost_usd: float | None = None
    region: str | None = None
    # the availability zone of a cloud run, which a relaunch after a spot reclaim leaves out
    zone: str | None = None
    instance_type: str | None = None
    # the instance type or GPU that the launch was told to take, None for the cheapest
    host_choice: str | None = None
    commit: str | None = None
    hours: float | None = None
    loop_args: tuple[str, ...] = ()
    deadline: datetime | None = None
    reserved_usd: float | None = None
    host_state: str | None = None
    instance_id: str | None = None
    stop_requested: bool = False
    pid: int | None = None
    # a cloud run whose end can no longer change: its host logged its last line, or its
    # termination by the schedule is past
    final: bool = False
    settled: bool = False
    # the candidates that the run promoted so far
    promotions: int = 0
    # the spot bid that the operator gave a cloud run, None for the one made from the price
    bid: float | None = None
    # the Auto Scaling group that starts the hosts of a cloud run, None for a run of one host
    group: str | None = None
    # the hosts that wrote to the run's log so far
    hosts: int = 0
    # the relaunches that the group may do, fixed at the launch
    relaunches: int = 0
    # what an hour of a cloud run's host costs at most
    usd_per_hour: float = 0.0

    @property
    def running(self) -> bool:
        return self.outcome not in ENDED


def ledger_entries(ledgers: Iterable[str]) -> list[dict[str, Any]]:
    """The run entries of the ledgers, the latest of each run, with `settled_usd` and
    `settled_at` of the line that settled it, if any. A line that is not a run's entry or a
    valid settlement is left out, and so is an entry released by a failed launch (settled at
    0)."""
    entries: dict[str, dict[str, Any]] = {}
    for ledger in ledgers:
        lines = []
        for text in ledger.splitlines():
            try:
                line = json.loads(text)
            except ValueError:
                continue
            if not isinstance(line, dict) or not isinstance(line.get("run_id"), str):
                continue
            if not is_settlement(line) or valid_settlement(line):
                lines.append(line)
        for booking in bookings(lines):
            if not booking.released:
                entry = {**booking.entry, **_settled(booking.settlement)}
                entries[booking.entry["run_id"]] = entry
    return list(entries.values())


def _settled(settlement: dict[str, Any] | None) -> dict[str, Any]:
    if settlement is None:
        return {}
    return {"settled_usd": settlement["settled_usd"], "settled_at": settlement.get("settled_at")}


def launched_at(entry: dict[str, Any]) -> datetime:
    return datetime.strptime(entry["launched_at"], LOG_TIME).replace(tzinfo=UTC)


def requested_hours(entry: dict[str, Any]) -> float:
    """The `--hours` of a run: its ledger entry reserves them up to the termination schedule."""
    return round(float(entry["hours"]) - TERMINATE_GRACE / timedelta(hours=1), 6)


def given_bid(entry: dict[str, Any]) -> float | None:
    """The spot bid that the operator gave a run: the max price of its ledger entry, unless that
    is the one made from the spot price without a bid."""
    spot, bid = entry.get("spot_price_usd"), float(entry["max_price_usd"])
    if spot is None or bid == max_price(float(spot), DEFAULT_PRICE_FACTOR):
        return None
    return bid


def is_local(run_id: str) -> bool:
    """Whether a run id is that of a loop run on this machine, which runs no particular commit."""
    match = RUN_ID.fullmatch(run_id)
    return match is not None and match.group(3) == LOCAL_LABEL


def run_started(run_id: str) -> datetime | None:
    match = RUN_ID.fullmatch(run_id)
    if not match:
        return None
    return datetime.strptime(match.group(1), RUN_ID_TIME).replace(tzinfo=UTC)


@dataclass(frozen=True)
class HostLog:
    """The summary of a host log and the time of its latest upload, if known."""

    summary: LogSummary
    uploaded: datetime | None = None


@dataclass(frozen=True)
class End:
    outcome: str
    at: datetime | None = None
    note: str | None = None


def _cause(summary: LogSummary) -> str | None:
    """The end a host's log announced: a spot interruption or a stop request, if any."""
    if summary.spot_interruption:
        return RECLAIMED
    return STOPPED if summary.stop_requested else None


def _interrupted(summary: LogSummary, deadline: datetime, now: datetime) -> str:
    """The cause of a host's TERM, from the lines before it."""
    if cause := _cause(summary):
        return cause
    ends = summary.last_time or now
    return DEADLINE if summary.deadline_warning or ends >= deadline else FAILED


def host_outcome(summary: LogSummary, deadline: datetime, now: datetime) -> str | None:
    """How a host ended by the last line of its log, None before that line."""
    if summary.host_end == INTERRUPTED:
        return _interrupted(summary, deadline, now)
    return summary.host_end


def _cloud_end(
    log: HostLog | None, host_state: str | None, deadline: datetime, now: datetime
) -> End:
    outcome = None if log is None else host_outcome(log.summary, deadline, now)
    if log is not None and outcome is not None:
        summary = log.summary
        return End(outcome, summary.last_time, summary.end_line)
    if host_state is None or host_state == UNKNOWN_HOST or host_state in ACTIVE_STATES:
        return End(BOOTING if log is None else RUNNING)
    # the host is gone without a last line in its log: it ended by the spot notice or stop it
    # logged, else at its deadline if it uploaded its log until then, else it failed
    if log is None:
        at = min(now, deadline + TERMINATE_GRACE)
        return End(FAILED, at, "the host ended without uploading its log")
    at = log.uploaded or log.summary.last_time or now
    outcome = _cause(log.summary) or (DEADLINE if at >= deadline - DEADLINE_WINDOW else FAILED)
    note = f"the host ended without a last line, its log was last uploaded at {at:{LOG_TIME}}"
    return End(outcome, at, note)


def has_ended(summary: LogSummary) -> bool:
    """Whether the last host of a log wrote its last line."""
    return summary.host_end is not None


def is_over(summary: LogSummary) -> bool:
    """Whether the last host of a log ended its run: any end but an interruption, after which a
    group starts the next host."""
    return summary.host_end not in (None, INTERRUPTED)


def _group_end(
    log: HostLog | None, host_state: str | None, deadline: datetime, now: datetime
) -> End:
    """The end of a run whose group starts a new host for one that is gone."""
    summary = log.summary if log is not None else LogSummary()
    if is_over(summary) or summary.stop_requested or summary.deadline_warning:
        end = _cloud_end(log, host_state, deadline, now)
        if end.outcome in ENDED and end.outcome != RECLAIMED:
            return end
    if host_state is None or host_state == UNKNOWN_HOST:
        return End(RUNNING)
    if host_state in ACTIVE_STATES:
        # before the first line of a new host, the log ends with the one before it
        return End(BOOTING if log is None or summary.host_end is not None else RUNNING)
    if now < deadline:
        return End(WAITING)
    return End(DEADLINE, deadline, "no host was left at the deadline")


def _group_cost(
    summary: LogSummary, host_state: str | None, now: datetime, rate: float, reserved: Any
) -> float:
    """What the hosts of a group cost by the lines of its log, without the time between them;
    never 0, which settles a launch that failed."""
    runs = host_state in ACTIVE_STATES and summary.host_end is None
    margin = max(summary.hosts, 1) * HOST_MARGIN.total_seconds()
    usd = (summary.host_seconds(now if runs else None) + margin) / 3600 * rate
    return usd if reserved is None else min(usd, float(reserved))


def cloud_run(
    entry: dict[str, Any],
    log: HostLog | None,
    host_state: str | None,
    now: datetime,
    instance_id: str | None = None,
) -> Run:
    """A cloud run from its ledger entry, its host log (None before the first upload) and the
    state of its host (None if not looked up, `terminated` if no host carries the run id)."""
    started = launched_at(entry)
    hours = requested_hours(entry)
    deadline = started + timedelta(hours=hours)
    group = entry.get("group")
    find_end = _cloud_end if group is None else _group_end
    end = find_end(log, host_state, deadline, now)
    elapsed = max(((end.at or now) - started).total_seconds(), 0.0)
    # at the max price, not the spot price at the launch: AWS bills each hour's spot price, up
    # to the max price, so the cost the page shows and settles never falls below the bill
    rate = float(entry["max_price_usd"]) + float(
        entry.get("overhead_usd_per_hour", OVERHEAD_USD_PER_HOUR)
    )
    summary = log.summary if log is not None else LogSummary()
    settled = entry.get("settled_usd")
    cost = elapsed / 3600 * rate
    if group is not None:
        cost = _group_cost(summary, host_state, now, rate, entry.get("reserved_usd"))
    logged_end = summary.host_end is not None and end.at == summary.last_time
    final = end.outcome in ENDED and (logged_end or now >= deadline + HOST_LOOKUP_MARGIN)
    return Run(
        run_id=entry["run_id"],
        kind=CLOUD,
        size=run_size(entry["run_id"]),
        outcome=end.outcome,
        stage=summary.stage,
        progress=summary.progress,
        stage_started=summary.stage_started,
        started=started,
        ended=end.at,
        elapsed_seconds=elapsed,
        end_line=end.note,
        match_result=summary.match_result,
        cost_usd=float(settled) if settled is not None else cost,
        region=entry.get("region"),
        zone=entry.get("availability_zone"),
        instance_type=entry.get("instance_type"),
        host_choice=entry.get("host_choice"),
        commit=entry.get("commit"),
        hours=hours,
        loop_args=tuple(entry.get("loop_args", ())),
        deadline=deadline,
        reserved_usd=entry.get("reserved_usd"),
        host_state=host_state,
        instance_id=instance_id,
        stop_requested=summary.stop_requested,
        final=final,
        settled=settled is not None,
        promotions=summary.promotions,
        bid=given_bid(entry),
        group=group,
        hosts=summary.hosts,
        relaunches=entry.get("relaunches", 0),
        usd_per_hour=rate,
    )


def cost_of_hosts(run: Run, started: int) -> float | None:
    """The cost of an ended group run of which AWS started `started` hosts: those that are not in
    its log ran for minutes, unless none is, when nobody knows for how long (None)."""
    if run.cost_usd is None or (started and not run.hosts):
        return None
    unlogged = max(started - run.hosts, 0) * (HOST_MARGIN / timedelta(hours=1))
    cost = run.cost_usd + unlogged * run.usd_per_hour
    return cost if run.reserved_usd is None else min(cost, run.reserved_usd)


def local_run(
    run_id: str, summary: LogSummary, alive: bool, modified: datetime, now: datetime
) -> Run:
    """A local run from the summary of its run log, whether its process runs, and when the log
    last changed."""
    if summary.loop_end is not None:
        outcome = summary.loop_end
    else:
        outcome = RUNNING if alive else FAILED
    started = summary.started or run_started(run_id)
    ended = modified if outcome in ENDED else None
    elapsed = ((ended or now) - started).total_seconds() if started is not None else None
    end_line = summary.end_line
    if outcome == FAILED and end_line is None:
        end_line = "the loop ended without a last line"
    return Run(
        run_id=run_id,
        kind=LOCAL,
        size=run_size(run_id),
        outcome=outcome,
        stage=summary.stage,
        progress=summary.progress,
        stage_started=summary.stage_started,
        started=started,
        ended=ended,
        elapsed_seconds=max(elapsed, 0.0) if elapsed is not None else None,
        end_line=end_line,
        match_result=summary.match_result,
        loop_args=_split(summary.loop_args) if summary.loop_args else (),
        pid=summary.pid,
        promotions=summary.promotions,
    )


def matches_of(run: Run, match_log: str) -> list[dict[str, Any]]:
    """The lines of a match log (`matches.jsonl`) of the run's size that finished during it."""
    matches = []
    for line in match_log.splitlines():
        try:
            match = json.loads(line)
            finished = datetime.fromisoformat(match["finished"])
        except (ValueError, KeyError, TypeError):
            continue
        if finished.tzinfo is None:
            finished = finished.replace(tzinfo=UTC)
        within = run.started is not None and run.started <= finished
        if (
            within
            and (run.ended is None or finished <= run.ended)
            and match.get("size") == run.size
        ):
            matches.append(match)
    return matches


def to_json(run: Run) -> dict[str, Any]:
    """The run as the dashboard's API gives it: times in ISO 8601."""
    fields: dict[str, Any] = {}
    for name, value in vars(run).items():
        if isinstance(value, datetime):
            fields[name] = value.strftime(LOG_TIME)
        elif isinstance(value, Progress):
            fields[name] = vars(value)
        elif isinstance(value, tuple):
            fields[name] = list(value)
        else:
            fields[name] = value
    fields["running"] = run.running
    return fields


def newest_first(runs: Sequence[Run]) -> list[Run]:
    epoch = datetime.min.replace(tzinfo=UTC)
    return sorted(runs, key=lambda run: (run.started or epoch, run.run_id), reverse=True)
