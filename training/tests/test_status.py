import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from go3d_training import runs
from go3d_training.cloud import Limits, MonthCost
from go3d_training.loop import MatchStep, PublishStep, SelfPlayStep, TrainStep
from go3d_training.status import (
    REFRESH_SECONDS,
    SETTING_UP,
    StatusWriter,
    host_status,
    latest_local_runs,
    latest_promotion,
    main,
    month_status,
    public_stage,
    run_status,
    size_status,
)
from go3d_training.train import TRAINING_SIZES

STARTED = datetime(2026, 12, 18, 15, 0, 0, tzinfo=UTC)
DEADLINE = STARTED + timedelta(hours=9)
NOW = STARTED + timedelta(hours=2, minutes=5)
RUN_ID = "20261218T150000Z-5-be4b25e"
BUCKET = "go3d-models-123456789012-eu-central-1"
COMMIT = "be4b25ed802f53f3eea454563710d0b0bb6a0efc"
MATCHES = "\n".join(
    json.dumps(line)
    for line in (
        {"generation": 1, "attempt": 1, "promoted": True, "candidate_wins": 58, "games": 100},
        {"generation": 2, "attempt": 1, "promoted": True, "candidate_wins": 61, "games": 100},
        {"generation": 3, "attempt": 1, "promoted": False, "candidate_wins": 40, "games": 100},
    )
)


def host_line(at: str, message: str) -> str:
    return f"2026-12-18T{at}Z go3d-training: {message}\n"


def loop_line(at: str, message: str) -> str:
    return f"2026-12-18T{at}Z {message}\n"


BOOT = host_line(
    "15:01:00", f"run {RUN_ID} of commit {COMMIT}, promotion-loop --size 5"
) + host_line("15:01:00", "deadline Fri Dec 19 00:00:00 UTC 2026, in 32340 s")
LOOP = (
    host_line("15:20:00", "promotion-loop")
    + loop_line("15:20:01", "promotion-loop: pid 4242 started at 2026-12-18T15:20:01Z: --size 5")
    + loop_line(
        "15:20:02",
        "promotion-loop: self-play of generation 2, batch 3: /opt/go3d/go-3/engine/target/"
        "universal/stage/bin/go-3d-engine -main go3d.engine.SelfPlay -- --size 5 --games 200",
    )
    + loop_line("16:00:00", "40 of 200 games played")
)


def test_a_host_before_its_loop_is_setting_up() -> None:
    status = host_status(BOOT, STARTED, DEADLINE, NOW)
    assert (status.state, status.stage, status.progress) == (SETTING_UP, None, None)


def test_a_running_host_has_its_stage_progress_and_times() -> None:
    status = host_status(BOOT + LOOP, STARTED, DEADLINE, NOW)
    assert status.state == runs.RUNNING
    assert status.stage == "self-play of generation 2, batch 3"
    assert status.progress == runs.Progress(40, 200, runs.GAMES)
    assert status.elapsed_seconds == 2 * 3600 + 5 * 60
    assert (status.started, status.deadline) == (STARTED, DEADLINE)


@pytest.mark.parametrize(
    ("end", "state"),
    [
        (host_line("16:30:00", "done: promotion-loop finished"), runs.DONE),
        (
            host_line("16:29:00", "spot interruption: AWS reclaims the host at 16:31")
            + host_line("16:30:00", "interrupted: the host shuts down"),
            runs.RECLAIMED,
        ),
        (host_line("16:30:00", "failed: promotion-loop, exit code 1"), runs.FAILED),
    ],
)
def test_an_ended_host_has_its_end_and_the_time_until_it(end: str, state: str) -> None:
    status = host_status(BOOT + LOOP + end, STARTED, DEADLINE, NOW + timedelta(hours=1))
    assert status.state == state
    assert status.elapsed_seconds == 90 * 60


def test_the_status_of_a_size_has_its_run_and_latest_promotion_and_no_ids() -> None:
    publish = loop_line("16:10:00", f"promotion-loop: publish of generation 2 to s3://{BUCKET}: x")
    run = host_status(BOOT + LOOP + publish, STARTED, DEADLINE, NOW)
    status = size_status(5, run, MATCHES, NOW)
    assert status == {
        "size": 5,
        "updated": "2026-12-18T17:05:00Z",
        "state": "running",
        "stage": "publish of generation 2",
        "progress": None,
        "started": "2026-12-18T15:00:00Z",
        "elapsed_seconds": 7500,
        "deadline": "2026-12-19T00:00:00Z",
        "latest_generation": 2,
        "promotion": {"wins": 61, "games": 100},
    }
    text = json.dumps(status)
    for secret in (RUN_ID, BUCKET, COMMIT, COMMIT[:7], "123456789012", "eu-central-1", "4242"):
        assert secret not in text


def test_a_size_without_a_promotion_is_at_generation_0() -> None:
    run = host_status(BOOT, STARTED, DEADLINE, NOW)
    status = size_status(5, run, "", NOW)
    assert (status["latest_generation"], status["promotion"]) == (0, None)


@pytest.mark.parametrize(
    ("stage", "public"),
    [
        ("self-play of generation 1, batch 2", "self-play of generation 1, batch 2"),
        ("training of candidate 3", "training of candidate 3"),
        ("match of candidate 3, attempt 2", "match of candidate 3, attempt 2"),
        (f"publish of generation 3 to s3://{BUCKET}", "publish of generation 3"),
        ("anything else", None),
        (None, None),
    ],
)
def test_a_stage_shows_only_what_the_page_may(stage, public) -> None:
    assert public_stage(stage) == public


def test_the_latest_promotion_skips_lines_that_are_no_promotion() -> None:
    log = MATCHES + '\nnot json\n{"generation": 4, "promoted": true}\n'
    assert latest_promotion(log) == {"generation": 2, "wins": 61, "games": 100}
    assert latest_promotion("") is None


def test_the_month_has_its_count_and_limit() -> None:
    month = month_status(MonthCost(9.0, 2.0, 6.456), Limits(10, 30), NOW)
    assert month == {
        "month": "2026-12",
        "counted_usd": 6.46,
        "limit_usd": 30,
        "as_of": "2026-12-18T17:05:00Z",
    }


def local(run_id: str, started: datetime) -> runs.Run:
    return runs.Run(run_id, runs.LOCAL, 5, runs.RUNNING, None, None, started, None, 0)


def cloud(run_id: str, started: datetime) -> runs.Run:
    return runs.Run(run_id, runs.CLOUD, 5, runs.DONE, None, None, started, None, 0)


def test_the_dashboard_writes_a_size_whose_latest_run_is_local() -> None:
    older = local("20261218T100000Z-5-local", STARTED - timedelta(hours=5))
    newer = cloud(RUN_ID, STARTED)
    assert latest_local_runs([older, newer]) == {}
    latest = local("20261218T170000Z-5-local", NOW)
    assert latest_local_runs([older, newer, latest]) == {5: latest}
    assert run_status(latest).state == runs.RUNNING


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, args, stdin=None) -> str:
        self.calls.append((list(args), stdin))
        return ""


def test_the_writer_writes_a_changed_status_and_refreshes_an_unchanged_one() -> None:
    aws, now = Recorder(), [NOW]
    writer = StatusWriter(aws, lambda: "go3d-status-1a2b3c4d", "eu-central-1", lambda: now[0])
    assert writer.write("status/month.json", {"counted_usd": 1, "as_of": "a"})
    [(args, body)] = aws.calls
    assert args == [
        *("s3", "cp", "-", "s3://go3d-status-1a2b3c4d/status/month.json"),
        *("--content-type", "application/json", "--cache-control", "no-cache"),
        *("--region", "eu-central-1"),
    ]
    assert json.loads(body or "") == {"counted_usd": 1, "as_of": "a"}
    now[0] += timedelta(minutes=5)
    assert not writer.write("status/month.json", {"counted_usd": 1, "as_of": "b"})
    assert writer.write("status/month.json", {"counted_usd": 2, "as_of": "b"})
    now[0] += timedelta(minutes=11)
    assert writer.write("status/month.json", {"counted_usd": 2, "as_of": "c"})
    assert len(aws.calls) == 3


def test_without_a_status_bucket_nothing_is_written() -> None:
    aws = Recorder()
    assert not StatusWriter(aws, lambda: None, "eu-central-1", lambda: NOW).write("k", {})
    assert aws.calls == []


def test_the_host_prints_its_status(tmp_path: Path, capsys) -> None:
    log, matches = tmp_path / "training.log", tmp_path / "matches.jsonl"
    log.write_text(BOOT + LOOP)
    matches.write_text(MATCHES)
    started, deadline = int(STARTED.timestamp()), int(DEADLINE.timestamp())
    argv = ["host", "--size", "5", "--log", str(log), "--match-log", str(matches)]
    main([*argv, "--started", str(started), "--deadline", str(deadline)], clock=lambda: NOW)
    status = json.loads(capsys.readouterr().out)
    assert (status["state"], status["latest_generation"]) == ("running", 2)
    # a missing match log is a size without a promotion
    matches.unlink()
    main([*argv, "--started", str(started), "--deadline", str(deadline)], clock=lambda: NOW)
    assert json.loads(capsys.readouterr().out)["promotion"] is None


def test_the_page_shows_the_training_sizes() -> None:
    page = Path(__file__).resolve().parents[2] / "infra/terraform/go3d-readonly/status/index.html"
    sizes = ", ".join(map(str, TRAINING_SIZES))
    assert f"const SIZES = [{sizes}];" in page.read_text()


@pytest.mark.parametrize(
    ("step", "public"),
    [
        (SelfPlayStep(1, 2), "self-play of generation 1, batch 2"),
        (TrainStep(3), "training of candidate 3"),
        (MatchStep(3, 2), "match of candidate 3, attempt 2"),
        (PublishStep(3, BUCKET), "publish of generation 3"),
    ],
)
def test_the_stage_of_every_loop_step_is_shown(step, public) -> None:
    # the loop's own wording, which its run log and the dashboard read too
    assert public_stage(step.describe()) == public


def test_the_page_calls_a_status_stale_after_two_refreshes_of_its_writer() -> None:
    page = Path(__file__).resolve().parents[2] / "infra/terraform/go3d-readonly/status/index.html"
    assert f"const STALE_SECONDS = {2 * REFRESH_SECONDS};" in page.read_text()


def test_the_status_writer_loads_no_pytorch() -> None:
    # the host runs it every few minutes, next to the JVM steps
    script = "import sys, go3d_training.status; print('torch' in sys.modules)"
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.stdout.strip() == "False", result.stderr
