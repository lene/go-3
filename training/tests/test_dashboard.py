import http.client
import io
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_cloud import (
    BUCKET,
    COMMIT,
    INSTANCE,
    LEDGER,
    NOW,
    REGIONS,
    FakeAws,
    launched_host,
)
from test_cloud import (
    main as cloud_run,
)
from test_loop import SLEEPER, add_records, make_model

from go3d_training import dashboard as dashboard_module
from go3d_training.cloud import DEFAULT_STACK_REGION, RunOptions
from go3d_training.dashboard import (
    GITHUB_TIMEOUT_SECONDS,
    RELAUNCH_TRIES,
    REQUEST_HEADER,
    Config,
    Dashboard,
    DashboardError,
    LocalProcesses,
    github_commit,
    serve,
)
from go3d_training.loop import LoopOptions
from go3d_training.sources import TtlCache
from go3d_training.store import generation_dir, match_log_path

RUN_ID = "20261209T120000Z-7-be4b25e"
MASTER_HEAD = "5af7bc95fb87d576cfdfa448d835b370db1ef693"
LOG = f"s3://{BUCKET}/training/logs/{RUN_ID}.log"
MARKER = f"s3://{BUCKET}/training/control/{RUN_ID}/stop"


class BucketAws(FakeAws):
    """The fake AWS CLI, whose bucket lists every key under a prefix, with its ETag."""

    def list_objects_v2(self, region: str, args: list[str]) -> Any:
        bucket, prefix = (args[args.index(option) + 1] for option in ("--bucket", "--prefix"))
        root = f"s3://{bucket}/"
        keys = [uri[len(root) :] for uri in self.objects if uri.startswith(root + prefix)]
        etags = {key: f'"{hash(self.objects[root + key])}"' for key in keys}
        return {"Contents": [{"Key": key, "ETag": etags[key]} for key in sorted(keys)]}


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self):
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class FakeProcesses(LocalProcesses):
    """Loops that are started and stopped on paper: a start writes the loop's first line."""

    def __init__(self) -> None:
        super().__init__()
        self.commands: list[list[str]] = []
        self.running: set[int] = set()
        self.terminated: list[int] = []

    def start(self, args, cwd, log) -> int:
        self.commands.append(list(args))
        pid = 1000 + len(self.commands)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"promotion-loop: pid {pid} started at 2026-12-09T12:00:00Z: x\n")
        self.running.add(pid)
        return pid

    def alive(self, pid: int) -> bool:
        return pid in self.running

    def terminate(self, pid: int) -> None:
        self.terminated.append(pid)
        self.running.discard(pid)


@pytest.fixture
def aws() -> BucketAws:
    return BucketAws()


@pytest.fixture
def clock() -> Clock:
    return Clock()


def stack() -> RunOptions:
    return RunOptions(commit="", hours=0, loop_args=(), size=0)


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(stack(), tmp_path / "runs", tmp_path / "models", tmp_path, tmp_path / "dist")


def fake_github(repository: str, ref: str) -> str:
    """GitHub as the tests see it: the head of master and COMMIT are pushed, nothing else."""
    pushed = {"master": MASTER_HEAD, MASTER_HEAD: MASTER_HEAD, COMMIT: COMMIT, COMMIT[:7]: COMMIT}
    if ref not in pushed:
        raise DashboardError(f"{ref} is not on GitHub")
    return pushed[ref]


@pytest.fixture
def board(config, aws, clock) -> Dashboard:
    return Dashboard(config, aws, clock, FakeProcesses(), github=fake_github)


def launch_form(**changes: Any) -> dict[str, Any]:
    form = {"commit": COMMIT, "size": 7, "hours": 9, "loop_args": "--promotions 1"}
    return {**form, **changes}


def ledger_entry(run_id: str = RUN_ID, hours: float = 9, **changes: Any) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "launched_at": "2026-12-09T12:00:00Z",
        "region": "us-east-1",
        "availability_zone": "us-east-1a",
        "instance_type": "g6.xlarge",
        "spot_price_usd": 0.55,
        "max_price_usd": 0.66,
        "overhead_usd_per_hour": 0.015959,
        "hours": hours + 1 / 6,
        "reserved_usd": 6.2,
        "commit": COMMIT,
        "loop_args": ["--size", "7", "--promotions", "1"],
        **changes,
    }


def write_ledger(aws: BucketAws, *entries: dict[str, Any]) -> None:
    aws.objects[LEDGER] = "".join(json.dumps(entry) + "\n" for entry in entries)


def host_line(at: str, message: str) -> str:
    return f"2026-12-09T{at}Z go3d-training: {message}\n"


SELF_PLAY = (
    "promotion-loop: self-play of generation 1, batch 2: sbt engine/runMain go3d.engine.SelfPlay "
    "--size 7 --generation 1 --games 200 --seed 2 --resume\n"
)
RECLAIMED = (
    host_line("12:05:00", "promotion-loop")
    + SELF_PLAY
    + host_line("13:00:00", "spot interruption: AWS reclaims the host at 2026-12-09T13:02:00Z")
    + host_line("13:00:40", "interrupted: the host shuts down (deadline or spot interruption)")
)


def view(board: Dashboard) -> dict[str, Any]:
    [run] = [run for run in board.runs_view()["runs"] if run["run_id"] == RUN_ID]
    return run


# watching


def test_a_cloud_run_shows_the_stage_and_games_of_its_log(board, aws, clock) -> None:
    write_ledger(aws, ledger_entry())
    aws.hosts["us-east-1"] = [launched_host(INSTANCE, RUN_ID)]
    assert view(board)["outcome"] == "booting"
    clock.advance(seconds=31)
    aws.objects[LOG] = (
        host_line("12:05:00", "promotion-loop") + SELF_PLAY + "50 of 200 games played"
    )
    clock.advance(hours=1)
    run = view(board)
    assert run["outcome"] == "running"
    assert run["stage"] == "self-play of generation 1, batch 2"
    assert run["progress"] == {"done": 50, "total": 200, "unit": "games"}
    assert run["host_state"] == "running"
    assert run["instance_id"] == INSTANCE
    assert run["cost_usd"] == pytest.approx((1 + 31 / 3600) * (0.55 + 0.015959))
    assert board.runs_view()["note"] == "auto-relaunch works only while the dashboard runs"


def test_a_region_that_cannot_be_asked_leaves_its_runs_unknown(board, aws) -> None:
    other = "20261209T120000Z-5-be4b25e"
    write_ledger(aws, ledger_entry(), ledger_entry(other, region="eu-west-3"))
    aws.objects[LOG] = host_line("12:05:00", "promotion-loop") + SELF_PLAY
    aws.failing.add(("describe-instances", "us-east-1"))
    shown = {run["run_id"]: run for run in board.runs_view()["runs"]}
    assert (shown[RUN_ID]["host_state"], shown[RUN_ID]["outcome"]) == ("unknown", "running")
    assert shown[other]["host_state"] == "terminated"


def test_a_slow_fetch_of_one_key_does_not_hold_up_another(clock) -> None:
    # a page waited for every listing of the bucket while the generations listed theirs
    cache: TtlCache[str] = TtlCache(clock, 30)
    started, release = threading.Event(), threading.Event()

    def slow() -> str:
        started.set()
        release.wait(10)
        return "slow"

    waiting = threading.Thread(target=lambda: cache.get("slow", slow))
    waiting.start()
    assert started.wait(5)
    begun = time.monotonic()
    assert cache.get("other", lambda: "fast") == "fast"
    assert time.monotonic() - begun < 1
    release.set()
    waiting.join(5)
    assert cache.get("slow", lambda: "again") == "slow"


def test_bucket_reads_are_cached_for_30_seconds(board, aws, clock) -> None:
    write_ledger(aws, ledger_entry())
    aws.objects[LOG] = host_line("12:05:00", "done: promotion-loop finished")
    board.runs_view()
    calls = len(aws.calls)
    board.runs_view()
    assert len(aws.calls) == calls
    clock.advance(seconds=31)
    board.runs_view()
    # the listings again, but not the objects, which did not change
    assert [call[1] for call in aws.calls[calls:]] == ["list-objects-v2", "list-objects-v2"]


def test_an_ended_run_is_not_looked_up(board, aws) -> None:
    write_ledger(aws, ledger_entry())
    aws.objects[LOG] = host_line("12:05:00", "done: promotion-loop finished")
    assert view(board)["outcome"] == "done"
    assert not aws.operations("describe-instances")


def test_the_run_detail_has_the_log_tail_and_the_matches_of_the_run(board, aws, clock) -> None:
    write_ledger(aws, ledger_entry())
    lines = [f"{n} of 200 games played" for n in range(1, 301)]
    aws.objects[LOG] = SELF_PLAY + "\n".join(lines) + "\n"
    state_log = f"s3://{BUCKET}/training/state/7/models/matches.jsonl"
    aws.objects[state_log] = (
        '{"size": 7, "generation": 1, "finished": "2026-12-01T00:00:00Z"}\n'
        '{"size": 7, "generation": 2, "finished": "2026-12-09T12:30:00Z"}\n'
    )
    clock.advance(hours=1)
    detail = board.run_detail(RUN_ID)
    assert len(detail["log"]) == 200
    assert detail["log"][-1] == "300 of 200 games played"
    assert [match["generation"] for match in detail["matches"]] == [2]


def test_an_unknown_run_is_refused(board, aws) -> None:
    write_ledger(aws, ledger_entry())
    with pytest.raises(DashboardError, match="no run 20261209T120000Z-9-x"):
        board.run_detail("20261209T120000Z-9-x")
    with pytest.raises(DashboardError, match="not a run id"):
        board.run_detail("../../etc")


def test_the_month_is_its_reservations_against_the_limit(board, aws) -> None:
    write_ledger(aws, ledger_entry(), ledger_entry("x", reserved_usd=5.78))
    assert board.month() == {
        "month": "2026-12",
        "reserved_usd": pytest.approx(11.98),
        "month_limit_usd": 30.0,
        "run_limit_usd": 10.0,
    }


def test_the_spot_prices_are_the_five_cheapest_offers(board, aws) -> None:
    prices = board.prices()
    assert [
        (o["region"], o["zone"], o["instance_type"], o["price_usd"]) for o in prices["offers"]
    ] == [
        ("us-east-1", "us-east-1a", "g6.xlarge", 0.55),
        ("us-west-2", "us-west-2a", "g4dn.xlarge", 0.56),
        ("eu-central-1", "eu-central-1a", "g6.xlarge", 0.65),
        ("eu-central-1", "eu-central-1b", "g4dn.xlarge", 0.7),
    ]
    assert prices["error"] is None
    calls = len(aws.calls)
    board.prices()
    assert len(aws.calls) == calls


def test_a_failed_survey_keeps_the_last_good_list(board, aws) -> None:
    good = board.prices()["offers"]
    aws.failing.add(("describe-regions", DEFAULT_STACK_REGION))
    prices = board.prices(refresh=True)
    assert "AccessDenied" in prices["error"]
    assert prices["offers"] == good
    aws.failing = {("get-service-quota", region) for region in REGIONS}
    prices = board.prices(refresh=True)
    assert "no offer, AWS errors" in prices["error"]
    assert prices["offers"] == good


def test_the_defaults_leave_the_commit_to_github(board) -> None:
    defaults = board.defaults()
    assert "commit" not in defaults
    assert defaults["sizes"] == [5, 7, 9]


# the commit of a launch, which the host clones from GitHub


def test_an_empty_commit_launches_the_head_of_master_on_github(board) -> None:
    assert board.plan_launch(launch_form(commit=""))["commit"] == MASTER_HEAD


def test_an_abbreviated_commit_launches_its_full_hash(board) -> None:
    assert board.plan_launch(launch_form(commit=COMMIT[:7]))["commit"] == COMMIT


def test_a_commit_github_lacks_is_refused_before_anything_is_spent(board, aws) -> None:
    with pytest.raises(DashboardError, match="not on GitHub"):
        board.plan_launch(launch_form(commit="0008f1e"))
    assert not aws.operations("run-instances")
    assert LEDGER not in aws.objects


def test_github_commit_asks_the_commit_api_for_the_bare_hash(monkeypatch) -> None:
    asked = []

    def urlopen(request, timeout):
        asked.append((request.full_url, request.get_header("Accept"), timeout))
        return io.BytesIO(f"{MASTER_HEAD}\n".encode())

    monkeypatch.setattr(dashboard_module.urllib.request, "urlopen", urlopen)
    assert github_commit("https://github.com/lene/go-3.git", "master") == MASTER_HEAD
    url = "https://api.github.com/repos/lene/go-3/commits/master"
    assert asked == [(url, "application/vnd.github.sha", GITHUB_TIMEOUT_SECONDS)]


@pytest.mark.parametrize(
    ("failure", "problem"),
    [
        (urllib.error.HTTPError("u", 422, "Unprocessable", {}, None), "0008f1e is not on GitHub"),
        (urllib.error.HTTPError("u", 404, "Not Found", {}, None), "0008f1e is not on GitHub"),
        (urllib.error.HTTPError("u", 403, "Forbidden", {}, None), "GitHub answers 403"),
        (urllib.error.URLError("timed out"), "GitHub does not answer"),
    ],
)
def test_github_commit_names_what_went_wrong(monkeypatch, failure, problem) -> None:
    def urlopen(request, timeout):
        raise failure

    monkeypatch.setattr(dashboard_module.urllib.request, "urlopen", urlopen)
    with pytest.raises(DashboardError, match=problem):
        github_commit("https://github.com/lene/go-3.git", "0008f1e")


def test_github_commit_needs_a_github_repository() -> None:
    with pytest.raises(DashboardError, match="not a GitHub repository"):
        github_commit("https://gitlab.com/go-3/go-3.git", "master")


# launching


def test_a_confirmed_plan_launches_as_cloud_run_does(board, aws, clock) -> None:
    plan = board.plan_launch(launch_form(relaunches=2))
    assert plan["offers"][0]["description"].startswith("g6.xlarge in us-east-1a")
    assert plan["reservation"]["usd"] == pytest.approx((9 + 1 / 6) * (0.66 + 0.015959), abs=1e-4)
    assert plan["month"] == {
        "reserved_usd": 0,
        "after_usd": pytest.approx(plan["reservation"]["usd"]),
        "limit_usd": 30.0,
    }
    assert "cloud-run: choice: g6.xlarge in us-east-1a" in "\n".join(plan["lines"])
    assert not aws.operations("run-instances")
    job = board.confirm_launch(plan["plan_id"])
    assert job["state"] == "queued"
    assert board.work_once(timeout=1)
    [done] = board.jobs_view()["jobs"]
    assert done["state"] == "done", done["error"]
    assert done["run_id"] == RUN_ID
    # the same request and ledger entry as cloud-run's, at the same time
    reference = BucketAws()
    cloud_run(
        ["--commit", COMMIT, "--hours", "9", "--", "--size", "7", "--promotions", "1"],
        aws_factory=lambda profile: reference,
        clock=lambda: NOW,
    )
    assert aws.operations("run-instances") == reference.operations("run-instances")
    assert aws.objects[LEDGER] == reference.objects[LEDGER]
    assert aws.operations("create-schedule") == reference.operations("create-schedule")
    assert board.settings.get(RUN_ID) == {"relaunches": 2, "used": 0}


def test_a_refused_plan_launches_nothing(board, aws) -> None:
    from go3d_training.cloud import CloudError

    with pytest.raises(CloudError, match="per-run limit of 10.00 USD"):
        board.plan_launch(launch_form(hours=16))
    aws.hosts["us-west-2"] = [launched_host("i-0running", "20261208T090000Z-5-abcdef0")]
    with pytest.raises(CloudError, match="training host i-0running"):
        board.plan_launch(launch_form())
    assert not aws.operations("run-instances")
    assert LEDGER not in aws.objects


@pytest.mark.parametrize(
    ("form", "problem"),
    [
        (launch_form(commit="main"), "not a commit hash"),
        (launch_form(hours=0), "more than 0"),
        (launch_form(hours="x"), "must be a number"),
        (launch_form(size=6), "must be one of 5, 7, 9"),
        (launch_form(loop_args="--size 9 --promotions 1"), "its own field"),
        (launch_form(loop_args="--promotions"), "expected one argument"),
        (launch_form(loop_args="--promotions 1 --bucket go3d-x"), "adds --bucket"),
        (launch_form(loop_args="'unclosed"), "No closing quotation"),
        (launch_form(relaunches=1.5), "whole number"),
        (launch_form(relaunches=-1), "whole number"),
    ],
)
def test_a_launch_form_that_is_not_valid_is_refused(board, aws, form, problem) -> None:
    with pytest.raises(DashboardError, match=problem):
        board.plan_launch(form)
    assert aws.calls == []


def test_a_plan_whose_offers_got_dearer_launches_nothing(board, aws) -> None:
    plan = board.plan_launch(launch_form())
    for region in REGIONS:
        aws.prices[region] = [
            (name, zone, f"{float(price) + 0.01:.4f}") for name, zone, price in aws.prices[region]
        ]
    board.confirm_launch(plan["plan_id"])
    board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "failed"
    assert "gone or dearer" in job["error"]
    assert not aws.operations("run-instances")


def test_a_plan_launches_only_the_offers_shown(board, aws) -> None:
    plan = board.plan_launch(launch_form())
    # a cheaper offer that was not shown is not taken
    aws.prices["us-west-2"] = [("g4dn.xlarge", "a", "0.5600"), ("g4dn.xlarge", "b", "0.1000")]
    board.confirm_launch(plan["plan_id"])
    board.work_once(timeout=1)
    sent = json.loads(aws.operations("run-instances")[0][-1 - 4])
    assert sent["SubnetId"] == "subnet-us-east-1a"


def test_a_plan_is_confirmed_once_and_expires(board, clock) -> None:
    plan = board.plan_launch(launch_form())
    board.confirm_launch(plan["plan_id"])
    with pytest.raises(DashboardError, match="gone or expired"):
        board.confirm_launch(plan["plan_id"])
    late = board.plan_launch(launch_form())
    clock.advance(minutes=11)
    with pytest.raises(DashboardError, match="gone or expired"):
        board.confirm_launch(late["plan_id"])


def test_no_job_waiting_runs_nothing(board) -> None:
    assert not board.work_once(timeout=0.01)


# stopping


def test_a_stop_writes_the_marker_and_the_page_says_when_the_host_ignores_it(
    board, aws, clock
) -> None:
    write_ledger(aws, ledger_entry())
    aws.objects[LOG] = host_line("12:05:00", "promotion-loop") + SELF_PLAY
    aws.hosts["us-east-1"] = [launched_host(INSTANCE, RUN_ID)]
    board.stop(RUN_ID)
    assert aws.objects[MARKER] == "stop requested at 2026-12-09T12:00:00Z\n"
    assert view(board)["stop_requested_at"] == "2026-12-09T12:00:00Z"
    assert view(board)["stop_note"] is None
    clock.advance(minutes=3)
    note = view(board)["stop_note"]
    assert "a host launched with a bootstrap before the stop marker ignores it" in note
    assert f"--instance-ids {INSTANCE} --region us-east-1" in note


def test_a_stop_that_the_host_logged_ends_as_stopped(board, aws, clock) -> None:
    write_ledger(aws, ledger_entry())
    aws.objects[LOG] = host_line("12:05:00", "promotion-loop") + SELF_PLAY
    aws.hosts["us-east-1"] = [launched_host(INSTANCE, RUN_ID)]
    board.stop(RUN_ID)
    aws.objects[LOG] += host_line("12:01:00", "stop requested: 2026-12-09T12:00:00+00:00")
    clock.advance(minutes=3)
    assert view(board)["stop_note"] is None
    aws.objects[LOG] += host_line("12:02:00", "stopped: the stop marker s3://b/k is set")
    clock.advance(minutes=1)
    assert view(board)["outcome"] == "stopped"


def test_an_ended_run_cannot_be_stopped(board, aws) -> None:
    write_ledger(aws, ledger_entry())
    aws.objects[LOG] = host_line("12:05:00", "done: promotion-loop finished")
    with pytest.raises(DashboardError, match="has ended: done"):
        board.stop(RUN_ID)
    assert MARKER not in aws.objects


# relaunching after a reclaim


def reclaimed(aws: BucketAws, board: Dashboard, relaunches: int, **settings: Any) -> None:
    write_ledger(aws, ledger_entry(loop_args=["--size", "7", "--promotions", "2"], hours=4))
    aws.objects[LOG] = RECLAIMED
    board.set_relaunches(RUN_ID, {"count": relaunches})
    if settings:
        board.settings.update(RUN_ID, **settings)


def test_a_reclaimed_run_is_relaunched_with_its_ledger_entry(board, aws, clock) -> None:
    reclaimed(aws, board, 2)
    clock.advance(hours=1)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    [sent] = [
        json.loads(call[call.index("--cli-input-json") + 1])
        for call in aws.operations("run-instances")
    ]
    script = sent["UserData"]
    assert f"set -- --size 7 --promotions 2 --bucket {BUCKET}\n" in script
    assert f"COMMIT={COMMIT}\n" in script
    assert f"DEADLINE={int(clock.now.timestamp()) + 4 * 3600}\n" in script
    relaunched = "20261209T130000Z-7-be4b25e"
    assert job["run_id"] == relaunched
    assert board.settings.get(RUN_ID)["relaunched_as"] == relaunched
    assert board.settings.get(relaunched) == {"relaunches": 2, "used": 1, "parent": RUN_ID}
    # relaunched once only
    clock.advance(minutes=1)
    board.watch()
    assert not board.work_once(timeout=0.01)


def test_a_run_whose_relaunches_are_used_up_is_not_relaunched(board, aws, clock) -> None:
    reclaimed(aws, board, 1, used=1)
    board.watch()
    assert not board.work_once(timeout=0.01)


def test_a_stopped_run_is_not_relaunched(board, aws) -> None:
    reclaimed(aws, board, 1, stop_requested_at="2026-12-09T12:59:00Z")
    board.watch()
    assert not board.work_once(timeout=0.01)


def test_a_run_launched_again_by_hand_is_not_relaunched(board, aws) -> None:
    later = ledger_entry("20261209T130000Z-7-be4b25e", launched_at="2026-12-09T13:00:00Z")
    write_ledger(aws, ledger_entry(), later)
    aws.objects[LOG] = RECLAIMED
    board.set_relaunches(RUN_ID, {"count": 1})
    board.watch()
    assert not board.work_once(timeout=0.01)


def test_a_failed_relaunch_that_keeps_its_ledger_entry_is_tried_again(board, aws, clock) -> None:
    # the launch fails but leaves a host, which is terminated, and the ledger keeps its entry
    reclaimed(aws, board, 1)
    clock.advance(hours=1)
    aws.failing |= {("run-instances", region) for region in REGIONS}
    aws.host_after_failure = "20261209T130000Z-7-be4b25e"
    board.watch()
    assert board.work_once(timeout=1)
    assert board.settings.get(RUN_ID)["tries"] == 1
    assert len(aws.objects[LEDGER].splitlines()) == 2
    aws.failing.clear()
    aws.hosts.clear()
    clock.advance(minutes=20)
    board.watch()
    assert board.work_once(timeout=1)
    job = board.jobs_view()["jobs"][0]
    assert job["state"] == "done", job["error"]
    assert board.settings.get(RUN_ID)["relaunched_as"] == "20261209T132000Z-7-be4b25e"


def test_any_failure_of_a_relaunch_counts_as_a_try(board, aws, monkeypatch) -> None:
    reclaimed(aws, board, 1)

    def broken(*args: Any) -> None:
        raise RuntimeError("a bug")

    monkeypatch.setattr(dashboard_module.cloud, "plan_run", broken)
    board.watch()
    assert board.work_once(timeout=1)
    settings = board.settings.get(RUN_ID)
    assert (settings["tries"], settings["last_error"]) == (1, "RuntimeError: a bug")
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "failed"


def test_a_reclaimed_run_waits_for_its_host_to_end(board, aws, clock) -> None:
    reclaimed(aws, board, 1)
    shutting = launched_host(INSTANCE, RUN_ID)
    shutting["State"] = {"Name": "shutting-down"}
    aws.hosts["us-east-1"] = [shutting]
    board.watch()
    assert not board.work_once(timeout=0.01)
    aws.hosts["us-east-1"] = []
    clock.advance(seconds=31)
    board.watch()
    assert board.work_once(timeout=1)


def test_without_capacity_a_relaunch_is_tried_every_20_minutes_9_times(board, aws, clock) -> None:
    reclaimed(aws, board, 1)
    aws.failing |= {("run-instances", region) for region in REGIONS}
    for attempt in range(1, RELAUNCH_TRIES + 1):
        board.watch()
        assert board.work_once(timeout=1)
        settings = board.settings.get(RUN_ID)
        assert settings["tries"] == attempt
        assert "every launch failed" in settings["last_error"]
        clock.advance(minutes=19)
        board.watch()
        assert not board.work_once(timeout=0.01)
        clock.advance(minutes=1)
    run = view(board)
    assert run["relaunch"]["gave_up"] is True
    assert run["relaunch"]["next_try"] is None
    board.watch()
    assert not board.work_once(timeout=0.01)
    assert len(aws.objects[LEDGER].splitlines()) == 1


@pytest.mark.parametrize(
    "end",
    [
        "done: promotion-loop finished",
        "failed: promotion-loop, exit code 1",
        "stopped: the stop marker s3://b/k is set",
        "interrupted: the host shuts down (deadline or spot interruption)",
    ],
)
def test_only_a_spot_interruption_relaunches(board, aws, clock, end) -> None:
    write_ledger(aws, ledger_entry())
    aws.objects[LOG] = SELF_PLAY + host_line("13:00:00", end)
    board.set_relaunches(RUN_ID, {"count": 3})
    board.watch()
    assert not board.work_once(timeout=0.01)


def test_relaunches_are_set_on_cloud_runs_from_those_used(board, aws, config) -> None:
    reclaimed(aws, board, 2, used=1)
    with pytest.raises(DashboardError, match="used 1 relaunches"):
        board.set_relaunches(RUN_ID, {"count": 0})
    with pytest.raises(DashboardError, match="whole number from 0 to 20"):
        board.set_relaunches(RUN_ID, {"count": 21})
    board.processes.start([], config.repository, config.runs / "20261209T120000Z-5-local.log")
    with pytest.raises(DashboardError, match="only a cloud run"):
        board.set_relaunches("20261209T120000Z-5-local", {"count": 1})


# local runs


def test_a_local_run_starts_with_its_run_log_and_stops_with_term(board, config) -> None:
    started = board.start_local({"size": 5, "loop_args": "--promotions 1 --device cpu"})
    log = config.runs / "20261209T120000Z-5-local.log"
    assert started == {"run_id": log.stem, "pid": 1001}
    [command] = board.processes.commands
    assert command == [
        sys.executable,
        *("-m", "go3d_training.loop", "--size", "5", "--promotions", "1", "--device", "cpu"),
        *("--log", str(log.resolve())),
    ]
    [run] = board.runs_view()["runs"]
    assert (run["kind"], run["outcome"], run["pid"]) == ("local", "running", 1001)
    with pytest.raises(DashboardError, match="a local run is running already"):
        board.start_local({"size": 7, "loop_args": "--promotions 1"})
    board.stop(log.stem)
    assert board.processes.terminated == [1001]
    log.write_text(log.read_text() + "promotion-loop: stopped by TERM: the next run goes on\n")
    [run] = board.runs_view()["runs"]
    assert run["outcome"] == "stopped"


def test_a_local_run_is_refused_while_the_one_started_has_no_pid_line_yet(board, config) -> None:
    board.start_local({"size": 5, "loop_args": "--promotions 1"})
    (config.runs / "20261209T120000Z-5-local.log").write_text("")
    with pytest.raises(DashboardError, match="running already: pid 1001"):
        board.start_local({"size": 5, "loop_args": "--promotions 1"})


@pytest.mark.parametrize(
    ("loop_args", "problem"),
    [
        ("--promotions 1 --log x.log", "leave --log out"),
        ("--promotions 1 --lo x.log", "leave --log out"),
        ("", "required: --promotions"),
        ("--promotions 1 --siz 7", "in its own field"),
        ("--promotions 1 --size=7", "in its own field"),
    ],
)
def test_a_local_start_that_is_not_valid_is_refused(board, loop_args, problem) -> None:
    with pytest.raises(DashboardError, match=problem):
        board.start_local({"size": 5, "loop_args": loop_args})
    assert board.processes.commands == []


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_a_real_local_loop_shows_its_stage_and_stops(tmp_path, aws) -> None:
    models, records = tmp_path / "models", tmp_path / "selfplay"
    make_model(generation_dir(models, 5, 0))
    options = LoopOptions(size=5, promotions=1, models=models, records=records)
    add_records(options, 0, 0)
    config = Config(stack(), tmp_path / "runs", models, tmp_path, tmp_path / "dist")
    board = Dashboard(config, aws)
    stores = f"--models {models} --records {records} --repository {tmp_path}"
    started = board.start_local(
        {"size": 5, "loop_args": f"--promotions 1 {stores} --sbt {shlex.quote(SLEEPER)}"}
    )
    log = config.runs / f"{started['run_id']}.log"
    deadline = time.monotonic() + 60
    while "\nstep " not in (log.read_text() if log.is_file() else ""):
        assert time.monotonic() < deadline, "the step did not start"
        time.sleep(0.1)
    [run] = board.runs_view()["runs"]
    assert (run["outcome"], run["stage"]) == ("running", "self-play of generation 0, batch 1")
    board.stop(run["run_id"])
    deadline = time.monotonic() + 30
    while board.runs_view()["runs"][0]["outcome"] == "running":
        assert time.monotonic() < deadline, "the loop did not stop"
        time.sleep(0.1)
    [run] = board.runs_view()["runs"]
    assert run["outcome"] == "stopped"
    assert run["end_line"].startswith("promotion-loop: stopped by TERM")


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="reads /proc")
def test_a_loop_that_the_dashboard_did_not_start_is_seen_and_stopped() -> None:
    # a loop of another dashboard or a shell: its command line names the loop module
    sleep = [sys.executable, "-c", "import time; time.sleep(60)"]
    loop = subprocess.Popen([*sleep, "go3d_training.loop"], start_new_session=True)
    other = subprocess.Popen(sleep)
    try:
        processes = LocalProcesses()
        assert processes.alive(loop.pid)
        assert not processes.alive(other.pid)
        processes.terminate(loop.pid)
        assert loop.wait(timeout=10) == -signal.SIGTERM
        assert not processes.alive(loop.pid)
    finally:
        for process in (loop, other):
            process.kill()
            process.wait()


def test_the_local_matches_come_from_the_store(board, config) -> None:
    board.start_local({"size": 5, "loop_args": "--promotions 1"})
    path = match_log_path(config.models, 5)
    path.parent.mkdir(parents=True)
    path.write_text('{"size": 5, "generation": 1, "finished": "2026-12-09T12:00:00Z"}\n')
    detail = board.run_detail("20261209T120000Z-5-local")
    assert [match["generation"] for match in detail["matches"]] == [1]
    assert detail["log"][0].startswith("promotion-loop: pid 1001")


def test_settings_survive_a_restart(board, config, aws, clock) -> None:
    board.settings.update(RUN_ID, relaunches=3)
    again = Dashboard(config, aws, clock, FakeProcesses())
    assert again.settings.get(RUN_ID) == {"relaunches": 3}


# HTTP


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def server(board, config):
    config.static.mkdir()
    (config.static / "index.html").write_text("<p>dashboard</p>")
    (config.static / "app.js").write_text("console.log(1)")
    # port 0: the server takes a free port, and its checks name that port
    running = serve(board, 0)
    thread = threading.Thread(target=running.serve_forever, daemon=True)
    thread.start()
    yield running.server_address[1]
    running.shutdown()
    running.server_close()


def request(
    port: int, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None
) -> tuple[int, str, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request(
        method,
        path,
        body=None if body is None else json.dumps(body),
        headers={"Host": f"127.0.0.1:{port}", **(headers or {})},
    )
    response = connection.getresponse()
    return response.status, response.getheader("Content-Type") or "", response.read()


POST = {REQUEST_HEADER: "1", "Content-Type": "application/json"}


def test_the_api_answers_in_json(server, aws) -> None:
    write_ledger(aws, ledger_entry())
    status, kind, body = request(server, "GET", "/api/runs")
    assert (status, kind) == (200, "application/json")
    assert [run["run_id"] for run in json.loads(body)["runs"]] == [RUN_ID]
    status, _, body = request(server, "GET", "/api/nothing")
    assert status == 404


def test_the_api_names_a_refusal(server, aws) -> None:
    status, _, body = request(server, "POST", "/api/launch/plan", launch_form(hours=0), POST)
    assert (status, json.loads(body)) == (400, {"error": "the hours must be more than 0"})
    status, _, body = request(server, "POST", "/api/launch/plan", launch_form(hours=16), POST)
    assert status == 502
    assert "per-run limit" in json.loads(body)["error"]


def test_the_generations_and_test_matches_are_served(server, config) -> None:
    make_model(generation_dir(config.models, 5, 0))
    make_model(generation_dir(config.models, 5, 1))
    status, _, body = request(server, "GET", "/api/generations")
    assert status == 200
    sizes = {size["size"]: size for size in json.loads(body)["sizes"]}
    assert [row["generation"] for row in sizes[5]["generations"]] == [0, 1]
    # the fake AWS's bucket has generation 0 of size 7
    assert [row["bucket"] for row in sizes[7]["generations"]] == [True]
    test = {"size": 5, "generation": 1, "opponent": {"generation": 1}, "games": 2}
    status, _, body = request(server, "POST", "/api/tests", test, POST)
    assert (status, json.loads(body)) == (400, {"error": "generation 1 cannot play itself"})
    test = {**test, "opponent": {"strategy": "closestToCenter"}, "simulations": 4}
    status, _, body = request(server, "POST", "/api/tests", test, POST)
    assert status == 200
    job = json.loads(body)
    assert (job["state"], job["request"]["opponent"]) == ("queued", {"strategy": "closestToCenter"})
    status, _, body = request(server, "POST", f"/api/tests/{job['job_id']}/stop", {}, POST)
    assert (status, json.loads(body)["state"]) == (200, "stopped")
    status, _, body = request(server, "GET", "/api/tests")
    view = json.loads(body)
    assert [listed["job_id"] for listed in view["jobs"]] == [job["job_id"]]
    assert view["replay_server"] == 'sbt "runMain go3d.server.GoServer --save-dir runs/test-games"'


def test_the_defaults_name_the_strategies_of_a_test_match(board) -> None:
    defaults = board.defaults()
    assert "closestToCenter" in defaults["strategies"]
    assert (defaults["max_games"], defaults["server_max_games"]) == (1000, 10)


def test_a_post_needs_the_dashboards_header_and_json(server, aws) -> None:
    status, _, _ = request(server, "POST", "/api/prices", {}, {"Content-Type": "application/json"})
    assert status == 403
    status, _, _ = request(server, "POST", "/api/prices", {}, {REQUEST_HEADER: "1"})
    assert status == 403
    status, _, body = request(server, "POST", "/api/prices", {}, POST)
    assert status == 200
    assert json.loads(body)["offers"]
    status, _, _ = request(server, "POST", "/api/prices", [1], POST)
    assert status == 400


@pytest.mark.parametrize(
    ("length", "status"), [("-1", 400), ("many", 400), (str(64 * 1024 + 1), 413)]
)
def test_a_post_with_a_bad_or_large_length_is_refused(server, length, status) -> None:
    connection = http.client.HTTPConnection("127.0.0.1", server, timeout=10)
    connection.putrequest("POST", "/api/prices", skip_host=True)
    for name, value in {"Host": f"127.0.0.1:{server}", **POST, "Content-Length": length}.items():
        connection.putheader(name, value)
    connection.endheaders()
    assert connection.getresponse().status == status


def test_another_host_or_origin_is_refused(server) -> None:
    status, _, _ = request(server, "GET", "/api/defaults", headers={"Host": f"evil.test:{server}"})
    assert status == 403
    origin = {"Origin": "http://evil.test", **POST}
    status, _, _ = request(server, "POST", "/api/prices", {}, origin)
    assert status == 403
    status, _, _ = request(server, "GET", "/api/defaults", headers={"Host": f"localhost:{server}"})
    assert status == 200


def test_the_front_end_is_served_from_its_build(server) -> None:
    assert request(server, "GET", "/")[2] == b"<p>dashboard</p>"
    status, kind, body = request(server, "GET", "/app.js")
    assert (status, body) == (200, b"console.log(1)")
    assert "javascript" in kind
    assert request(server, "GET", "/../../etc/passwd")[2] == b"<p>dashboard</p>"


def test_an_unbuilt_front_end_says_how_to_build_it(board, config) -> None:
    port = free_port()
    running = serve(board, port)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    try:
        assert b"npm run build" in request(port, "GET", "/")[2]
    finally:
        running.shutdown()
        running.server_close()


def test_an_error_in_a_route_is_a_server_error(server, board, monkeypatch) -> None:
    monkeypatch.setattr(board, "defaults", lambda: 1 / 0)
    status, _, body = request(server, "GET", "/api/defaults")
    assert status == 500
    assert "ZeroDivisionError" in json.loads(body)["error"]


def test_the_server_binds_the_loopback_address_only(board) -> None:
    running = serve(board, free_port())
    try:
        assert running.server_address[0] == "127.0.0.1"
    finally:
        running.server_close()


def test_main_serves_until_interrupted(monkeypatch, tmp_path, capsys) -> None:
    served: list[Any] = []

    def interrupted(self) -> None:
        served.append(self.server_address)
        raise KeyboardInterrupt

    monkeypatch.setattr(dashboard_module.ThreadingHTTPServer, "serve_forever", interrupted)
    port = free_port()
    dashboard_module.main(
        ["--port", str(port), "--runs", str(tmp_path / "runs")], aws_factory=lambda p: BucketAws()
    )
    assert served == [("127.0.0.1", port)]
    assert "auto-relaunch works only while the dashboard runs" in capsys.readouterr().out


def test_main_runs_the_test_matches_with_its_options_and_stops_them(monkeypatch, tmp_path) -> None:
    worked = threading.Event()
    made: list[Any] = []

    class SpyMatches(dashboard_module.TestMatches):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.stopped = False
            made.append(self)

        def work_once(self, timeout: float | None = None) -> bool:
            worked.set()
            time.sleep(0.05)
            return False

        def stop_all(self) -> None:
            self.stopped = True

    def interrupted(self) -> None:
        # the worker of the test matches runs while the dashboard serves
        assert worked.wait(10)
        raise KeyboardInterrupt

    monkeypatch.setattr(dashboard_module, "TestMatches", SpyMatches)
    monkeypatch.setattr(dashboard_module.ThreadingHTTPServer, "serve_forever", interrupted)
    options = ["--sbt", "sbt -batch", "--device", "cpu", "--parallel", "4"]
    dashboard_module.main(
        ["--port", "0", "--runs", str(tmp_path / "runs"), *options],
        aws_factory=lambda p: BucketAws(),
    )
    [matches] = made
    assert (matches.sbt, matches.device, matches.parallel) == ("sbt -batch", "cpu", 4)
    assert matches.runs == (tmp_path / "runs").resolve()
    assert matches.stopped


@pytest.mark.parametrize("parallel", ["0", "-1", "x"])
def test_main_refuses_a_parallel_that_is_not_positive(tmp_path, parallel) -> None:
    with pytest.raises(SystemExit):
        dashboard_module.main(["--runs", str(tmp_path / "runs"), "--parallel", parallel])


def test_main_refuses_a_second_dashboard_on_the_same_runs(monkeypatch, tmp_path) -> None:
    # two dashboards on different ports would both relaunch the same reclaimed run
    monkeypatch.setattr(
        dashboard_module.ThreadingHTTPServer, "serve_forever", lambda self: pytest.fail()
    )
    runs = tmp_path / "runs"
    with dashboard_module.single_instance(runs):
        with pytest.raises(SystemExit, match="another training-dashboard uses"):
            dashboard_module.main(
                ["--port", "0", "--runs", str(runs)], aws_factory=lambda p: BucketAws()
            )
