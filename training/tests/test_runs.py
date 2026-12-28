import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_cloud import (
    bootstrap,
    in_an_hour,
    outcome,
    start_bootstrap,
    stubbed_host,
    wait_for_the_loop,
)

from go3d_training.runs import (
    BOOTING,
    CLOUD,
    DEADLINE,
    DONE,
    EPOCHS,
    EXCEEDED_REJECTIONS,
    FAILED,
    GAMES,
    LOCAL,
    RECLAIMED,
    RUNNING,
    STOPPED,
    WAITING,
    HostLog,
    Progress,
    cloud_run,
    ledger_entries,
    local_run,
    matches_of,
    newest_first,
    requested_hours,
    summarize,
    tail,
    to_json,
)

LAUNCHED = datetime(2026, 12, 10, 8, 0, 0, tzinfo=UTC)
RUN_ID = "20261210T080000Z-9-be4b25e"
LOCAL_ID = "20261214T100000Z-5-local"
# the run of test_cloud's stubbed host
BOOTSTRAP_RUN = "20261209T120000Z-5-be4b25e"
# the overhead of the root volume and the public IPv4 address, per hour
OVERHEAD = 100 * 0.08 / 730 + 0.005


def entry(**changes) -> dict:
    """A ledger entry of `cloud-run` for 9 hours, reserved up to 10 minutes after them."""
    return {
        "run_id": RUN_ID,
        "launched_at": "2026-12-10T08:00:00Z",
        "region": "eu-west-3",
        "availability_zone": "eu-west-3a",
        "instance_type": "g4dn.xlarge",
        "spot_price_usd": 0.06,
        "max_price_usd": 0.072,
        "overhead_usd_per_hour": round(OVERHEAD, 6),
        "hours": 9 + 1 / 6,
        "reserved_usd": 0.81,
        "commit": "be4b25ed802f53f3eea454563710d0b0bb6a0efc",
        "loop_args": ["--size", "9", "--promotions", "1"],
        **changes,
    }


def host_line(at: str, message: str) -> str:
    return f"2026-12-10T{at}Z go3d-training: {message}"


SBT = "sbt engine/runMain go3d.engine"
SELF_PLAY = (
    f"promotion-loop: self-play of generation 1, batch 1: {SBT}.SelfPlay --size 9 --generation 1 "
    "--games 200 --seed 1 --simulations 200 --resume"
)
MATCH = (
    f"promotion-loop: match of candidate 2, attempt 1: {SBT}.Match --size 9 --generation 2 "
    "--games 100 --threshold 55 --seed 1 --resume"
)
TRAINING = "promotion-loop: training of candidate 2: python -m go3d_training.train --size 9"
BOOT = [
    host_line(
        "08:01:00", "run 20261210T080000Z-9-be4b25e of commit be4b25e, promotion-loop --size 9"
    ),
    host_line("08:01:00", "installing openjdk-21-jdk-headless"),
    host_line("08:05:00", "promotion-loop"),
    "promotion-loop: pid 4242 started at 2026-12-10T08:05:01Z: --size 9 --promotions 1 --log x",
]


REJECTED = 'candidate 30 was rejected 5 times in a row, last match: {"size": 5}'


def log(*lines: str) -> str:
    return "\n".join([*BOOT, *lines]) + "\n"


def run_of(
    text: str | None,
    state: str | None = "running",
    now: datetime | None = None,
    uploaded: datetime | None = None,
):
    log = HostLog(summarize(text), uploaded) if text is not None else None
    return cloud_run(entry(), log, state, now or LAUNCHED + timedelta(hours=2))


# log summaries


def test_the_stage_and_games_of_a_self_play_come_from_the_log():
    summary = summarize(log(SELF_PLAY, "[info] 10 of 200 games played", "20 of 200 games played"))
    assert summary.stage == "self-play of generation 1, batch 1"
    assert summary.progress == Progress(20, 200, GAMES)
    assert summary.pid == 4242
    assert summary.started == datetime(2026, 12, 10, 8, 5, 1, tzinfo=UTC)


def test_the_stage_starts_at_the_time_of_its_line_if_it_has_one():
    timed = summarize(log(f"2026-12-10T08:30:00Z {SELF_PLAY}", "20 of 200 games played"))
    assert timed.stage_started == datetime(2026, 12, 10, 8, 30, tzinfo=UTC)
    later = summarize(log(SELF_PLAY, f"2026-12-10T09:00:00Z {TRAINING}"))
    assert later.stage_started == datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    assert summarize(log(SELF_PLAY)).stage_started is None


def test_a_resumed_self_play_counts_the_games_recorded_already():
    resumed = "playing 40 of 200 games, 160 recorded already"
    assert summarize(log(SELF_PLAY, resumed)).progress == Progress(160, 200, GAMES)
    played = summarize(log(SELF_PLAY, resumed, "2 of 40 games played"))
    assert played.progress == Progress(162, 200, GAMES)


def test_a_resumed_match_counts_the_games_an_earlier_run_played():
    assert summarize(log(MATCH)).progress == Progress(0, 100, GAMES)
    assert summarize(log(MATCH, "5 of 40 games played")).progress == Progress(65, 100, GAMES)


def test_a_finished_match_keeps_its_result():
    lines = (MATCH, "100 of 100 games played", "candidate won 60 of 100 games: 31 of 50 as Black")
    summary = summarize(log(*lines, "promotion-loop: match of candidate 2, attempt 1 took 9960 s"))
    assert summary.stage == "match of candidate 2, attempt 1"
    assert summary.match_result == "candidate won 60 of 100 games: 31 of 50 as Black"


def test_the_promotions_of_a_run_are_counted():
    promoted = "promoted with more than 55 wins: /opt/go3d/go-3/models/7/2"
    rejected = "rejected with 48 wins: /opt/go3d/go-3/models/7/candidates/3"
    assert summarize(log(MATCH, rejected)).promotions == 0
    assert summarize(log(MATCH, promoted, SELF_PLAY, MATCH, rejected, promoted)).promotions == 2


def test_training_counts_its_epochs():
    lines = (TRAINING, "epoch 1: policy loss 4.8, value loss 0.9", "epoch 2: policy loss 4.7")
    assert summarize(log(*lines)).progress == Progress(2, 2, EPOCHS)  # the recipe of size 9
    size_7 = TRAINING.replace("--size 9", "--size 7")
    assert summarize(log(size_7, *lines[1:])).progress == Progress(2, 10, EPOCHS)
    assert summarize(log(size_7)).progress == Progress(0, 10, EPOCHS)


def test_a_publish_has_no_progress():
    line = "promotion-loop: publish of generation 2 to s3://go3d-models-1: sbt engine/runMain x"
    summary = summarize(log(line))
    assert summary.stage == "publish of generation 2 to s3://go3d-models-1"
    assert summary.progress is None


def timed(text: str) -> str:
    """A log as the loop writes it now: its own lines and those of its steps with the time in
    front, the host's lines as they were."""
    return "".join(
        line if " go3d-training: " in line else f"2026-12-10T09:00:00Z {line}"
        for line in text.splitlines(keepends=True)
    )


@pytest.mark.parametrize(
    "lines",
    [
        (SELF_PLAY, "20 of 200 games played"),
        (TRAINING, "epoch 2: policy loss 4.7"),
        (
            MATCH,
            "5 of 40 games played",
            "candidate won 60 of 100 games: 31 of 50 as Black",
            "promotion-loop: 1 promoted, generation 2 is the latest",
        ),
    ],
)
def test_a_log_with_times_in_front_of_the_loop_lines_reads_as_one_without(lines):
    old = log(*lines)
    # only the stage's start differs: the untimed log has no time for it
    assert replace(summarize(timed(old)), stage_started=None) == summarize(old)
    assert summarize(timed(old)).pid == 4242


def test_a_log_with_the_gpu_load_after_the_time_reads_as_one_without():
    old = log(MATCH, "5 of 40 games played", "candidate won 60 of 100 games: 31 of 50 as Black")
    # the loop's lines only: the host's own lines have no load
    loaded = "".join(
        line if " go3d-training: " in line else f"2026-12-10T09:00:00Z gpu 43% 153/15360 MiB {line}"
        for line in old.splitlines(keepends=True)
    )
    assert summarize(loaded) == summarize(timed(old))


def test_the_host_before_the_loop_has_no_stage():
    summary = summarize("\n".join(BOOT[:2]))
    assert summary.stage is None


def test_tail_gives_the_last_lines():
    assert tail("a\nb\nc\n", 2) == ["b", "c"]


# cloud runs


def test_a_run_without_a_log_is_booting():
    run = run_of(None)
    assert run.outcome == BOOTING
    assert run.running
    assert run.kind == CLOUD
    assert run.size == 9


def test_a_cloud_run_has_the_region_and_zone_of_its_ledger_entry():
    run = run_of(None)
    assert (run.region, run.zone) == ("eu-west-3", "eu-west-3a")
    assert cloud_run(entry(availability_zone=None), None, None, LAUNCHED).zone is None


def test_a_running_run_has_its_elapsed_time_and_cost_so_far():
    run = run_of(log(SELF_PLAY, "20 of 200 games played"))
    assert run.outcome == RUNNING
    assert run.stage == "self-play of generation 1, batch 1"
    assert run.progress == Progress(20, 200, GAMES)
    assert run.elapsed_seconds == 2 * 3600
    # at the max price, which AWS may bill, not the spot price at the launch
    assert run.cost_usd == pytest.approx(2 * (0.072 + OVERHEAD), abs=1e-5)
    assert run.hours == pytest.approx(9)
    assert run.deadline == LAUNCHED + timedelta(hours=9)


@pytest.mark.parametrize(
    ("lines", "outcome"),
    [
        ((host_line("09:00:00", "done: promotion-loop finished"),), DONE),
        ((host_line("09:00:00", "stopped: the stop marker s3://b/k is set"),), STOPPED),
        ((host_line("09:00:00", "failed: promotion-loop, exit code 1"),), FAILED),
        ((host_line("08:00:30", "deadline: it passed before the run started"),), DEADLINE),
        (
            (
                host_line("09:00:00", "spot interruption: AWS reclaims the host at 09:02:00Z ({})"),
                host_line(
                    "09:00:40", "interrupted: the host shuts down (deadline or spot interruption)"
                ),
            ),
            RECLAIMED,
        ),
        (
            (
                host_line("09:00:00", "stop requested: 2026-12-10T08:59:30+00:00 (s3://b/k)"),
                host_line(
                    "09:00:40", "interrupted: the host shuts down (deadline or spot interruption)"
                ),
            ),
            STOPPED,
        ),
        (
            (
                host_line("16:57:00", "deadline: the run is still going, the host powers off at x"),
                host_line(
                    "17:00:00", "interrupted: the host shuts down (deadline or spot interruption)"
                ),
            ),
            DEADLINE,
        ),
        (
            (host_line("09:00:40", "interrupted: the host shuts down (deadline or spot interrup"),),
            FAILED,
        ),
    ],
)
def test_the_last_line_of_the_host_is_the_outcome(lines, outcome):
    run = run_of(log(SELF_PLAY, *lines), state=None)
    assert run.outcome == outcome
    assert not run.running
    assert run.end_line == lines[-1].split(": ", 1)[1]
    assert run.ended == datetime.strptime(lines[-1][:20], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def test_a_host_that_failed_because_the_loop_gave_up_exceeded_its_rejections():
    rejected = f"promotion-loop: exceeded rejections: {REJECTED}"
    failed = host_line("09:00:00", "failed: promotion-loop, exit code 1")
    run = run_of(log(SELF_PLAY, rejected, failed), state=None)
    assert run.outcome == EXCEEDED_REJECTIONS
    assert not run.running
    assert run.end_line == rejected


def test_a_host_whose_loop_stalled_shows_the_diagnosis():
    stalled = "promotion-loop: stalled: candidate 10 won 141 of 300 games. Causes: x"
    failed = host_line("09:00:00", "failed: promotion-loop, exit code 1")
    run = run_of(log(SELF_PLAY, stalled, failed), state=None)
    assert (run.outcome, run.end_line, run.running) == ("stalled", stalled, False)


def test_the_cost_of_an_ended_run_stops_at_its_last_line():
    run = run_of(
        log(host_line("09:00:00", "done: promotion-loop finished")), now=LAUNCHED + timedelta(1)
    )
    assert run.elapsed_seconds == 3600
    assert run.cost_usd == pytest.approx(0.072 + OVERHEAD, abs=1e-5)


def test_a_run_costs_its_elapsed_time_at_its_max_price_plus_the_overhead():
    # 2 h at a spot price of 0.10 and a max price of 0.12, with 0.01 overhead
    prices = {"spot_price_usd": 0.10, "max_price_usd": 0.12, "overhead_usd_per_hour": 0.01}
    done = log(host_line("10:00:00", "done: promotion-loop finished"))
    run = cloud_run(entry(**prices), HostLog(summarize(done)), None, LAUNCHED + timedelta(hours=3))
    assert run.cost_usd == pytest.approx(0.26)


def test_a_host_gone_without_a_log_failed():
    late = LAUNCHED + timedelta(hours=10)
    run = run_of(None, state="terminated", now=late)
    assert run.outcome == FAILED
    assert run.end_line == "the host ended without uploading its log"
    # its cost is the most it can have been: up to its termination by the schedule
    assert run.ended == LAUNCHED + timedelta(hours=9, minutes=10)


def test_a_host_gone_without_a_last_line_ended_at_its_last_upload():
    uploaded = LAUNCHED + timedelta(hours=1, minutes=30)
    run = run_of(
        log(SELF_PLAY), state="terminated", now=LAUNCHED + timedelta(hours=12), uploaded=uploaded
    )
    assert run.outcome == FAILED
    assert run.ended == uploaded
    assert run.elapsed_seconds == 90 * 60
    assert run.end_line.endswith("its log was last uploaded at 2026-12-10T09:30:00Z")
    near_deadline = LAUNCHED + timedelta(hours=8, minutes=52)
    late = run_of(log(SELF_PLAY), "terminated", LAUNCHED + timedelta(hours=12), near_deadline)
    assert late.outcome == DEADLINE


@pytest.mark.parametrize(
    ("line", "outcome"),
    [
        ("spot interruption: AWS reclaims the host at 09:32:00Z ({})", RECLAIMED),
        ("stop requested: 2026-12-10T09:29:30+00:00 (s3://b/k)", STOPPED),
    ],
)
def test_a_host_gone_before_its_last_line_ended_by_the_cause_it_logged(line, outcome):
    # the host died within the spot notice, before it uploaded "interrupted: ..."
    uploaded = LAUNCHED + timedelta(hours=1, minutes=30)
    text = log(SELF_PLAY, host_line("09:30:00", line))
    run = run_of(text, state="terminated", now=LAUNCHED + timedelta(hours=12), uploaded=uploaded)
    assert run.outcome == outcome
    assert run.ended == uploaded


# runs of a group, whose hosts write one log


GROUP = {"group": f"go3d-training-{RUN_ID}"}
RECLAIM = (
    host_line("10:00:00", "spot interruption: AWS reclaims the host at 10:02:00Z ({})"),
    host_line("10:01:00", "interrupted: the host shuts down (deadline or spot interruption)"),
)
PROMOTION = "promoted with more than 55 wins: candidate won 60 of 100 games"
SECOND = host_line("12:00:00", "run 20261210T080000Z-9-be4b25e of commit be4b25e, promotion-loop")


def group_run(text: str | None, state: str | None, hours: float, **changes):
    log = HostLog(summarize(text)) if text is not None else None
    return cloud_run(entry(**GROUP, **changes), log, state, LAUNCHED + timedelta(hours=hours))


def test_a_new_host_clears_the_end_of_the_one_before():
    summary = summarize(log(MATCH, PROMOTION, *RECLAIM, SECOND))
    assert summary.hosts == 2
    assert (summary.host_end, summary.end_line, summary.spot_interruption) == (None, None, False)
    assert (summary.stage, summary.promotions) == (None, 1)
    again = summarize(log(MATCH, PROMOTION, *RECLAIM, SECOND, MATCH, PROMOTION))
    assert again.promotions == 2


def test_the_cost_of_a_group_run_leaves_out_the_time_without_a_host():
    text = log(*RECLAIM, SECOND, host_line("13:00:00", "done: promotion-loop finished"))
    run = group_run(text, None, 6)
    # the hosts ran from 8:01 to 10:01 and from 12:00 to 13:00, each with 10 minutes on top
    assert run.cost_usd == pytest.approx((3 + 1 / 3) * (0.072 + OVERHEAD), abs=1e-5)
    assert (run.outcome, run.hosts, run.final) == (DONE, 2, True)
    assert run.elapsed_seconds == 5 * 3600
    assert group_run(text, None, 6, reserved_usd=0.1).cost_usd == 0.1


def test_the_time_of_a_host_without_a_last_line_goes_to_the_last_line_of_its_loop():
    text = log(SELF_PLAY, "2026-12-10T09:31:00Z 20 of 200 games played", SECOND)
    run = group_run(text, "running", 5)
    # 90 minutes, and the hour since the second host started
    assert run.cost_usd == pytest.approx((2.5 + 1 / 3) * (0.072 + OVERHEAD), abs=1e-5)


@pytest.mark.parametrize("lines", [RECLAIM, (), RECLAIM[:1]])
def test_a_group_run_between_two_hosts_is_waiting(lines):
    run = group_run(log(SELF_PLAY, *lines), "terminated", 3)
    assert (run.outcome, run.running, run.final, run.ended) == (WAITING, True, False, None)


def test_a_group_run_whose_first_host_is_to_come_is_waiting():
    run = group_run(None, "terminated", 1)
    assert (run.outcome, run.hosts) == (WAITING, 0)


def test_a_group_run_with_a_new_host_is_booting_until_its_first_line():
    assert group_run(log(*RECLAIM), "running", 3).outcome == BOOTING
    assert group_run(log(*RECLAIM, SECOND), "running", 5).outcome == RUNNING


@pytest.mark.parametrize("text", [log(SELF_PLAY, *RECLAIM), None])
def test_a_group_run_after_its_deadline_has_ended(text):
    early = group_run(text, "terminated", 9.1)
    assert (early.outcome, early.final) == (DEADLINE, False)
    late = group_run(text, "terminated", 9.5)
    assert (late.outcome, late.final) == (DEADLINE, True)
    assert late.ended == LAUNCHED + timedelta(hours=9)
    # never 0, which would be the settlement of a launch that failed
    assert late.cost_usd > 0


@pytest.mark.parametrize(
    ("lines", "outcome"),
    [
        ((host_line("09:00:00", "failed: promotion-loop, exit code 1"),), FAILED),
        ((host_line("09:00:00", "stopped: the stop marker s3://b/k is set"),), STOPPED),
        (
            (host_line("09:00:00", "stop requested: 2026-12-10T08:59:30+00:00"), RECLAIM[1]),
            STOPPED,
        ),
        (
            (
                f"promotion-loop: exceeded rejections: {REJECTED}",
                host_line("09:00:00", "failed: promotion-loop, exit code 1"),
            ),
            EXCEEDED_REJECTIONS,
        ),
    ],
)
def test_a_group_run_that_ended_waits_for_no_host(lines, outcome):
    run = group_run(log(SELF_PLAY, *lines), "terminated", 3)
    assert (run.outcome, run.final) == (outcome, True)


def test_a_run_without_a_group_ends_as_before():
    run = run_of(log(SELF_PLAY, *RECLAIM), "terminated", LAUNCHED + timedelta(hours=3))
    assert (run.outcome, run.hosts) == (RECLAIMED, 1)


def test_an_unknown_host_state_counts_as_running():
    assert run_of(log(SELF_PLAY), state=None).outcome == RUNNING


def test_ledger_lines_that_are_not_run_entries_are_left_out():
    ledger = '{"run_id": "a", "x": 1}\n{"reserved_usd": 1}\nnot json\n[1]\n'
    assert ledger_entries([ledger, '{"run_id": "b"}\n']) == [
        {"run_id": "a", "x": 1},
        {"run_id": "b"},
    ]


def settlement(run_id: str, usd: float) -> str:
    return f'{{"run_id": "{run_id}", "settled_usd": {usd}, "settled_at": "2026-12-10T10:00:00Z"}}'


def test_a_settled_entry_carries_its_settlement_and_the_settlement_line_is_no_run():
    ledger = "\n".join([json.dumps(entry()), settlement(RUN_ID, 0.12), settlement(RUN_ID, 0.1)])
    [settled] = ledger_entries([ledger])
    assert settled == {**entry(), "settled_usd": 0.1, "settled_at": "2026-12-10T10:00:00Z"}


def test_an_entry_released_by_a_failed_launch_is_no_run():
    # the first offer failed and was settled at 0; the second launched; a third run failed
    other = "20261210T090000Z-9-be4b25e"
    ledger = "\n".join(
        [
            json.dumps(entry(region="us-east-1")),
            settlement(RUN_ID, 0),
            json.dumps(entry(region="us-west-2")),
            json.dumps(entry(run_id=other)),
            settlement(other, 0),
        ]
    )
    assert [(e["run_id"], e["region"]) for e in ledger_entries([ledger])] == [(RUN_ID, "us-west-2")]


def test_a_settled_run_costs_what_it_was_settled_at():
    settled = entry(settled_usd=0.3, settled_at="2026-12-10T10:00:00Z")
    text = log(host_line("09:00:00", "done: promotion-loop finished"))
    run = cloud_run(settled, HostLog(summarize(text)), None, LAUNCHED + timedelta(hours=2))
    assert (run.cost_usd, run.settled, run.final) == (0.3, True, True)


@pytest.mark.parametrize(
    ("text", "state", "hours", "final"),
    [
        (log(host_line("09:00:00", "done: promotion-loop finished")), None, 2, True),
        (log(SELF_PLAY), "running", 2, False),
        # gone without a last line: its end may still be uploaded until the schedule is past
        (log(SELF_PLAY), "terminated", 2, False),
        (None, "terminated", 2, False),
        (None, "terminated", 9 + 1 / 3, True),
    ],
)
def test_an_end_is_final_once_it_is_logged_or_the_schedule_is_past(text, state, hours, final):
    run = run_of(text, state=state, now=LAUNCHED + timedelta(hours=hours))
    assert (run.final, run.settled) == (final, False)


def test_requested_hours_leave_out_the_grace_of_the_schedule():
    assert requested_hours(entry()) == 9
    assert requested_hours(entry(hours=1 + 1 / 6)) == 1


# local runs


LOCAL_START = "promotion-loop: pid 77 started at 2026-12-14T10:00:00Z: --size 5 --promotions 1"
STARTED = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def local(lines: list[str], alive: bool):
    text = "\n".join([LOCAL_START, *lines]) + "\n"
    return local_run(
        LOCAL_ID, summarize(text), alive, STARTED + timedelta(hours=1), STARTED + timedelta(hours=2)
    )


@pytest.mark.parametrize(
    ("last", "outcome"),
    [
        ("promotion-loop: 1 promoted, generation 1 is the latest", DONE),
        ("promotion-loop: error: training of candidate 1 failed with exit code 2", FAILED),
        ("promotion-loop: stopped by TERM: the next run goes on from here", STOPPED),
        (f"promotion-loop: exceeded rejections: {REJECTED}", EXCEEDED_REJECTIONS),
        # as a loop before 0.7.116 said it
        (f"promotion-loop: error: {REJECTED}", EXCEEDED_REJECTIONS),
    ],
)
def test_the_last_line_of_a_local_run_is_its_outcome(last, outcome):
    run = local([SELF_PLAY, last], alive=False)
    assert run.outcome == outcome
    assert run.end_line == last
    assert run.elapsed_seconds == 3600
    assert run.kind == LOCAL
    assert run.cost_usd is None


def test_a_local_run_whose_process_runs_is_running():
    run = local([SELF_PLAY, "5 of 200 games played"], alive=True)
    assert run.outcome == RUNNING
    assert run.pid == 77
    assert run.size == 5
    assert run.elapsed_seconds == 2 * 3600
    assert run.loop_args == ("--size", "5", "--promotions", "1")


def test_a_local_run_that_ended_without_a_last_line_failed():
    run = local([SELF_PLAY], alive=False)
    assert run.outcome == FAILED
    assert run.end_line == "the loop ended without a last line"


def test_a_local_log_without_a_start_line_starts_with_its_id():
    run = local_run(LOCAL_ID, summarize(""), False, STARTED, STARTED)
    assert run.started == STARTED
    assert run.pid is None


# matches and the API's form


def test_the_matches_of_a_run_are_those_of_its_size_during_it():
    run = run_of(log(host_line("12:00:00", "done: promotion-loop finished")), state=None)
    lines = [
        '{"size": 9, "generation": 1, "finished": "2026-12-10T07:00:00Z"}',
        '{"size": 9, "generation": 2, "finished": "2026-12-10T11:00:00.123Z"}',
        '{"size": 7, "generation": 2, "finished": "2026-12-10T11:00:00Z"}',
        '{"size": 9, "generation": 3, "finished": "2026-12-10T13:00:00"}',
        "not json",
    ]
    assert [match["generation"] for match in matches_of(run, "\n".join(lines))] == [2]


def test_a_run_in_the_api_has_iso_times_and_plain_values():
    fields = to_json(run_of(log(SELF_PLAY, "20 of 200 games played")))
    assert fields["started"] == "2026-12-10T08:00:00Z"
    assert fields["progress"] == {"done": 20, "total": 200, "unit": GAMES}
    assert fields["loop_args"] == ["--size", "9", "--promotions", "1"]
    assert fields["running"] is True
    assert fields["ended"] is None


def test_runs_are_listed_newest_first():
    older = run_of(None)
    newer = local([], alive=True)
    assert [run.run_id for run in newest_first([older, newer])] == [LOCAL_ID, RUN_ID]


# the logs that the real cloud_bootstrap.sh writes on the stubbed host of test_cloud


@pytest.fixture
def host(tmp_path: Path) -> Path:
    return stubbed_host(tmp_path)


def bootstrap_run(log: str) -> object:
    summary = summarize(log)
    launched = summary.last_time
    assert launched is not None, "the bootstrap's time format is not the one the summary reads"
    started = entry(run_id=BOOTSTRAP_RUN, launched_at=f"{launched:%Y-%m-%dT%H:%M:%SZ}")
    return cloud_run(started, HostLog(summary, launched), None, launched, None)


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_a_bootstrap_that_finished_is_done(host: Path) -> None:
    _, log = bootstrap(host, in_an_hour())
    run = bootstrap_run(log)
    assert run.outcome == DONE
    assert run.end_line == "done: promotion-loop finished"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_a_bootstrap_with_a_spot_notice_is_reclaimed(host: Path) -> None:
    notice = host / "spot-notice"
    env = {"FAKE_LOOP_SECONDS": "120", "GO3D_WATCH_SECONDS": "1", "FAKE_SPOT_NOTICE": str(notice)}
    process = start_bootstrap(host, in_an_hour(), **env)
    wait_for_the_loop(host)
    notice.write_text('{"action": "terminate", "time": "2026-12-10T10:02:00Z"}')
    process.wait(timeout=30)
    _, log = outcome(host)
    assert summarize(log).spot_interruption
    assert bootstrap_run(log).outcome == RECLAIMED


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_a_bootstrap_with_the_stop_marker_is_stopped(host: Path) -> None:
    marker = host / "stop-marker"
    env = {"FAKE_LOOP_SECONDS": "120", "GO3D_WATCH_SECONDS": "1", "GO3D_STOP_TICKS": "2"}
    process = start_bootstrap(host, in_an_hour(), **env, FAKE_STOP_MARKER=str(marker))
    wait_for_the_loop(host)
    marker.write_text("stop")
    process.wait(timeout=30)
    _, log = outcome(host)
    assert summarize(log).stop_requested
    run = bootstrap_run(log)
    assert run.outcome == STOPPED
    assert run.end_line.startswith("stopped: the stop marker ")
