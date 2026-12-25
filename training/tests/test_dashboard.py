import base64
import http.client
import io
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_cloud import (
    ACCOUNT,
    BUCKET,
    COMMIT,
    INSTANCE,
    LEDGER,
    MONTH_LIMIT,
    NOW,
    REGIONS,
    FakeAws,
    etag,
    fleets,
    generation_zero,
    launched_host,
    three_zones,
)
from test_cloud import (
    main as cloud_run,
)
from test_loop import SLEEPER, add_records, make_model

from go3d_training import dashboard as dashboard_module
from go3d_training import loop, series
from go3d_training.cloud import (
    BID_REFUSAL,
    DEFAULT_STACK_REGION,
    RUN_TAG,
    CloudError,
    RunOptions,
)
from go3d_training.dashboard import (
    BRANCHES_SECONDS,
    GITHUB_BRANCH_PAGES,
    GITHUB_JSON,
    GITHUB_TIMEOUT_SECONDS,
    RELAUNCH_TRIES,
    REQUEST_HEADER,
    Config,
    Dashboard,
    DashboardError,
    LocalProcesses,
    branch_order,
    github_branches,
    github_commit,
    serve,
)
from go3d_training.gpu import FIELD
from go3d_training.launches import QUEUE_START_GUARD
from go3d_training.loop import LoopOptions
from go3d_training.runs import ledger_entries
from go3d_training.sources import TtlCache
from go3d_training.store import generation_dir, match_log_path

RUN_ID = "20261209T120000Z-7-be4b25e"
MASTER_HEAD = "5af7bc95fb87d576cfdfa448d835b370db1ef693"
LOG = f"s3://{BUCKET}/training/logs/{RUN_ID}.log"
MARKER = f"s3://{BUCKET}/training/control/{RUN_ID}/stop"
STATE = f"s3://{BUCKET}/training/control/{RUN_ID}/state.json"
CLAIM = f"s3://{BUCKET}/training/control/{RUN_ID}/relaunch"


class BucketAws(FakeAws):
    """The fake AWS CLI, whose bucket lists every key under a prefix, with its ETag."""

    def list_objects_v2(self, region: str, args: list[str]) -> Any:
        if "--delimiter" in args:
            return super().list_objects_v2(region, args)
        bucket, prefix = (args[args.index(option) + 1] for option in ("--bucket", "--prefix"))
        root = f"s3://{bucket}/"
        keys = [uri[len(root) :] for uri in self.objects if uri.startswith(root + prefix)]
        etags = {key: etag(self.objects[root + key]) for key in keys}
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
        self.environments: list[dict[str, str] | None] = []
        self.running: set[int] = set()
        self.terminated: list[int] = []

    def start(self, args, cwd, log, environment=None) -> int:
        self.commands.append(list(args))
        self.environments.append(environment)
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


BRANCH = "feat/dashboard-operations-ui"
BRANCH_HEAD = "0123456789abcdef0123456789abcdef01234567"


def fake_branches(repository: str) -> list[str]:
    return ["master", BRANCH]


@pytest.fixture
def board(config, aws, clock) -> Dashboard:
    return Dashboard(
        config, aws, clock, FakeProcesses(), github=fake_github, branches=fake_branches
    )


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
    assert run["cost_usd"] == pytest.approx((1 + 31 / 3600) * (0.66 + 0.015959))
    note = "queued launches, and relaunches of runs from before 0.8.7, work only while a dashboard"
    assert board.runs_view()["note"] == f"{note} runs"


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
    # the listings again (the ledger, the logs and the run state), but not the objects, which
    # did not change
    assert [call[1] for call in aws.calls[calls:]] == ["list-objects-v2"] * 3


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
        "settled_usd": 0,
        "counted_usd": pytest.approx(11.98),
        "remaining_usd": pytest.approx(18.02),
        "month_limit_usd": 30.0,
        "run_limit_usd": 10.0,
    }


def test_the_month_counts_the_settled_cost_of_a_settled_run(board, aws) -> None:
    # reserved 2.0, reclaimed at a cost of 0.30; a 1.0 run still running
    write_ledger(
        aws,
        ledger_entry(reserved_usd=2.0),
        ledger_entry("x", reserved_usd=1.0),
        {"run_id": RUN_ID, "settled_usd": 0.3, "settled_at": "2026-12-09T14:00:00Z"},
    )
    month = board.month()
    assert (month["reserved_usd"], month["settled_usd"]) == (3.0, pytest.approx(0.3))
    assert month["counted_usd"] == pytest.approx(1.3)
    assert month["remaining_usd"] == pytest.approx(30 - 1.3)


def test_cloud_run_and_the_dashboard_check_the_same_month(board, aws, capsys) -> None:
    write_ledger(
        aws,
        ledger_entry(reserved_usd=20.0),
        {"run_id": RUN_ID, "settled_usd": 0.3, "settled_at": "2026-12-09T14:00:00Z"},
    )
    # 6.20 USD fits the month only if the settled run counts its cost, not its 20 USD
    plan = board.plan_launch(launch_form())
    assert plan["month"]["counted_usd"] == board.month()["counted_usd"] == pytest.approx(0.3)
    cloud_run(
        ["--dry-run", "--commit", COMMIT, "--hours", "9", "--", "--size", "7", "--promotions", "1"],
        aws_factory=lambda profile: aws,
        clock=lambda: NOW,
    )
    assert "6.50 of 30.00 USD this month" in capsys.readouterr().out


# the monthly limit


def spent(aws: BucketAws) -> None:
    """A month that counts 11.38 USD, a float's error below it as a sum."""
    write_ledger(aws, ledger_entry(), ledger_entry("x", reserved_usd=5.18))


def test_a_raised_monthly_limit_is_shown_and_checked_at_once(board, aws) -> None:
    write_ledger(aws, ledger_entry(reserved_usd=25.0))
    assert board.month()["month_limit_usd"] == 30.0
    # 25 USD counted plus the 6.20 USD of a launch fits only under the new limit
    with pytest.raises(CloudError, match="over the monthly limit of 30.00 USD"):
        board.plan_launch(launch_form())
    month = board.set_month_limit({"month_limit_usd": 50})
    assert aws.parameters[MONTH_LIMIT] == "50"
    assert (month["month_limit_usd"], month["remaining_usd"]) == (50.0, 25.0)
    assert board.month() == month
    assert board.plan_launch(launch_form())["month"]["limit_usd"] == 50.0


@pytest.mark.parametrize("usd", [10, "10"])
def test_the_monthly_limit_may_be_the_per_run_limit(board, aws, usd) -> None:
    assert board.set_month_limit({"month_limit_usd": usd})["month_limit_usd"] == 10.0
    assert aws.parameters[MONTH_LIMIT] == "10"


def test_a_monthly_limit_below_the_per_run_limit_is_refused(board, aws) -> None:
    with pytest.raises(DashboardError, match="must be at least the per-run limit of 10.00 USD"):
        board.set_month_limit({"month_limit_usd": 9.99})
    assert not aws.operations("put-parameter")
    assert aws.parameters[MONTH_LIMIT] == "30"


def test_a_monthly_limit_below_the_months_cost_is_refused(board, aws) -> None:
    spent(aws)
    expected = "the monthly limit of 11.00 USD must be at least the 11.38 USD this month counts"
    with pytest.raises(DashboardError, match=expected):
        board.set_month_limit({"month_limit_usd": 11})
    assert not aws.operations("put-parameter")


def test_the_monthly_limit_may_be_the_months_cost(board, aws) -> None:
    spent(aws)
    board.set_month_limit({"month_limit_usd": 11.38})
    assert aws.parameters[MONTH_LIMIT] == "11.38"


def test_a_float_error_above_a_cent_is_not_counted_as_one(board, aws) -> None:
    # 10.3 + 0.3 sums to 10.600000000000001
    write_ledger(aws, ledger_entry(reserved_usd=10.3), ledger_entry("x", reserved_usd=0.3))
    board.set_month_limit({"month_limit_usd": 10.6})
    assert aws.parameters[MONTH_LIMIT] == "10.6"


def test_a_limit_under_the_next_cent_of_the_months_cost_is_refused(board, aws) -> None:
    write_ledger(aws, ledger_entry(), ledger_entry("x", reserved_usd=5.171))
    expected = "the monthly limit of 11.375 USD must be at least the 11.38 USD this month counts"
    with pytest.raises(DashboardError, match=expected):
        board.set_month_limit({"month_limit_usd": 11.375})
    assert not aws.operations("put-parameter")


@pytest.mark.parametrize("form", [{"month_limit_usd": v} for v in ("", "abc", "nan", "inf")] + [{}])
def test_a_monthly_limit_that_is_not_a_number_is_refused(board, aws, form) -> None:
    with pytest.raises(DashboardError, match="^the monthly limit must be a number$"):
        board.set_month_limit(form)
    assert not aws.operations("put-parameter")


@pytest.mark.parametrize("operation", ["get-parameters", "get-object", "put-parameter"])
def test_a_failed_aws_call_keeps_the_monthly_limit(server, board, aws, operation) -> None:
    assert board.month()["month_limit_usd"] == 30.0
    aws.failing.add((operation, DEFAULT_STACK_REGION))
    status, _, body = request(server, "POST", "/api/month/limit", {"month_limit_usd": 50}, POST)
    assert (status, json.loads(body)) == (
        502,
        {"error": f"aws {operation}: AccessDenied in eu-central-1"},
    )
    assert aws.parameters[MONTH_LIMIT] == "30"
    aws.failing.clear()
    assert board.month()["month_limit_usd"] == 30.0


def test_the_monthly_limit_is_set_through_the_api(server, aws) -> None:
    status, _, body = request(server, "POST", "/api/month/limit", {"month_limit_usd": 50})
    assert status == 403
    assert aws.parameters[MONTH_LIMIT] == "30"
    status, _, body = request(server, "POST", "/api/month/limit", {"month_limit_usd": 50}, POST)
    assert (status, json.loads(body)["month_limit_usd"]) == (200, 50.0)
    status, _, body = request(server, "POST", "/api/month/limit", {"month_limit_usd": 9}, POST)
    assert status == 400
    assert "per-run limit" in json.loads(body)["error"]
    assert aws.parameters[MONTH_LIMIT] == "50"


def test_the_spot_prices_are_the_five_cheapest_offers(board, aws) -> None:
    prices = board.prices()
    assert [
        (o["region"], o["zone"], o["instance_type"], o["price_usd"]) for o in prices["offers"]
    ] == [
        # by the cost of a game, in which an L4 is 2.9 times as fast as a T4
        ("us-east-1", "us-east-1a", "g6.xlarge", 0.55),
        ("eu-central-1", "eu-central-1a", "g6.xlarge", 0.65),
        ("us-west-2", "us-west-2a", "g4dn.xlarge", 0.56),
        ("eu-central-1", "eu-central-1b", "g4dn.xlarge", 0.7),
    ]
    assert [o["score"] for o in prices["offers"]] == [5, 5, 5, 5]
    assert prices["gpus"] == {
        "L4": {"price_usd": 0.55, "score": 5},
        "T4": {"price_usd": 0.56, "score": 5},
    }
    assert prices["no_scores"] is None
    assert prices["error"] is None
    calls = len(aws.calls)
    board.prices()
    assert len(aws.calls) == calls


def test_the_spot_prices_without_placement_scores_say_why(board, aws) -> None:
    aws.failing.add(("get-spot-placement-scores", "us-east-1"))
    prices = board.prices()
    assert [o["score"] for o in prices["offers"]] == [None] * 4
    assert prices["gpus"]["L4"] == {"price_usd": 0.55, "score": None}
    assert prices["no_scores"].startswith("no placement scores: aws get-spot-placement-scores")
    assert prices["error"] is None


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
    assert defaults["sizes"] == [5, 7, 9, 11, 13]


def test_the_defaults_give_the_loop_options_of_the_forms_from_the_loop(board) -> None:
    options = {option["name"]: option for option in board.defaults()["loop_options"]}
    assert list(options) == [
        "promotions",
        "max_rejections",
        "selfplay_games",
        "match_games",
        "threshold",
        "simulations",
        "parallel",
    ]
    assert options["promotions"]["default"] is None
    assert options["max_rejections"] == {
        "name": "max_rejections",
        "option": "--max-rejections",
        "default": loop.DEFAULT_MAX_REJECTIONS,
        "help": "give up once a candidate has this many rejections, also of earlier runs",
    }
    defaults = {name: option["default"] for name, option in options.items()}
    assert defaults == {
        "promotions": None,
        "max_rejections": loop.DEFAULT_MAX_REJECTIONS,
        "selfplay_games": loop.DEFAULT_SELFPLAY_GAMES,
        "match_games": loop.DEFAULT_MATCH_GAMES,
        "threshold": loop.DEFAULT_THRESHOLD,
        "simulations": loop.DEFAULT_SIMULATIONS,
        "parallel": loop.DEFAULT_PARALLEL,
    }
    assert all(option["help"] for option in options.values())


def test_the_loop_options_of_the_fields_are_what_the_loop_parses(board) -> None:
    promotions = 3
    options = board.defaults()["loop_options"]
    values = {
        option["name"]: promotions if option["default"] is None else option["default"]
        for option in options
    }
    args = [arg for option in options for arg in (option["option"], str(values[option["name"]]))]
    parsed = loop.parse_loop_options(["--size", "5", *args])
    assert {name: getattr(parsed, name) for name in values} == values
    assert values["promotions"] == promotions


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


class GithubAnswer(io.BytesIO):
    """An answer of GitHub's API: its body and its headers."""

    def __init__(self, body: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(body.encode())
        self.headers = headers or {}


def test_github_commit_asks_the_commit_api_for_the_bare_hash(monkeypatch) -> None:
    asked = []

    def urlopen(request, timeout):
        asked.append((request.full_url, request.get_header("Accept"), timeout))
        return GithubAnswer(f"{MASTER_HEAD}\n")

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


# the branches of the launch form


def rate_limited(reset: str = "1765371600") -> urllib.error.HTTPError:
    headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset}
    return urllib.error.HTTPError("u", 403, "rate limit exceeded", headers, None)  # type: ignore[arg-type]


def test_github_commit_names_a_used_up_rate_limit(monkeypatch) -> None:
    def urlopen(request, timeout):
        raise rate_limited()

    monkeypatch.setattr(dashboard_module.urllib.request, "urlopen", urlopen)
    with pytest.raises(DashboardError, match="rate limit .* used up until 13:00 UTC"):
        github_commit("https://github.com/lene/go-3.git", "master")


def test_github_branches_reads_every_page_master_first(monkeypatch) -> None:
    first = "https://api.github.com/repos/lene/go-3/branches?per_page=100"
    second = f"{first}&page=2"
    pages = {
        first: GithubAnswer(
            json.dumps([{"name": "zeta"}, {"name": "feat/a"}]),
            {"Link": f'<{second}>; rel="next", <{second}>; rel="last"'},
        ),
        second: GithubAnswer(json.dumps([{"name": "master"}, {"name": "alpha"}])),
    }
    asked = []

    def urlopen(request, timeout):
        asked.append((request.full_url, request.get_header("Accept")))
        return pages[request.full_url]

    monkeypatch.setattr(dashboard_module.urllib.request, "urlopen", urlopen)
    branches = github_branches("https://github.com/lene/go-3.git")
    assert branches == ["master", "alpha", "feat/a", "zeta"]
    assert asked == [(first, GITHUB_JSON), (second, GITHUB_JSON)]


def test_github_branches_reads_at_most_its_page_cap(monkeypatch) -> None:
    asked = []

    def urlopen(request, timeout):
        asked.append(request.full_url)
        following = f"https://api.github.com/repos/lene/go-3/branches?page={len(asked) + 1}"
        name = json.dumps([{"name": f"b{len(asked)}"}])
        return GithubAnswer(name, {"Link": f'<{following}>; rel="next"'})

    monkeypatch.setattr(dashboard_module.urllib.request, "urlopen", urlopen)
    branches = github_branches("https://github.com/lene/go-3.git")
    assert len(asked) == GITHUB_BRANCH_PAGES
    assert len(branches) == GITHUB_BRANCH_PAGES


def test_github_branches_follows_a_next_page_on_githubs_api_only(monkeypatch) -> None:
    asked = []

    def urlopen(request, timeout):
        asked.append(request.full_url)
        link = '<https://elsewhere.test/branches?page=2>; rel="next"'
        return GithubAnswer(json.dumps([{"name": "master"}]), {"Link": link})

    monkeypatch.setattr(dashboard_module.urllib.request, "urlopen", urlopen)
    assert github_branches("https://github.com/lene/go-3.git") == ["master"]
    assert asked == ["https://api.github.com/repos/lene/go-3/branches?per_page=100"]


@pytest.mark.parametrize(
    ("failure", "problem"),
    [
        (rate_limited(), "rate limit for this address is used up until 13:00 UTC"),
        (rate_limited(reset=""), "rate limit for this address is used up: the branches"),
        (urllib.error.HTTPError("u", 403, "Forbidden", {}, None), "GitHub answers 403"),  # type: ignore[arg-type]
        (urllib.error.HTTPError("u", 404, "Not Found", {}, None), "is not on GitHub"),  # type: ignore[arg-type]
        (urllib.error.URLError("offline"), "GitHub does not answer for the branches"),
    ],
)
def test_github_branches_names_what_went_wrong(monkeypatch, failure, problem) -> None:
    def urlopen(request, timeout):
        raise failure

    monkeypatch.setattr(dashboard_module.urllib.request, "urlopen", urlopen)
    with pytest.raises(DashboardError, match=problem):
        github_branches("https://github.com/lene/go-3.git")


def test_github_branches_refuses_an_answer_that_is_no_list(monkeypatch) -> None:
    monkeypatch.setattr(
        dashboard_module.urllib.request, "urlopen", lambda request, timeout: GithubAnswer("{}")
    )
    with pytest.raises(DashboardError, match="branch list"):
        github_branches("https://github.com/lene/go-3.git")


def test_the_branches_are_cached_for_five_minutes(config, aws, clock) -> None:
    asked = []

    def branches(repository: str) -> list[str]:
        asked.append(repository)
        return ["master", f"b{len(asked)}"]

    board = Dashboard(config, aws, clock, FakeProcesses(), github=fake_github, branches=branches)
    assert board.branches() == {"branches": ["master", "b1"]}
    clock.advance(seconds=BRANCHES_SECONDS - 1)
    assert board.branches() == {"branches": ["master", "b1"]}
    clock.advance(seconds=1)
    assert board.branches() == {"branches": ["master", "b2"]}
    assert asked == [config.stack.repository] * 2


def test_a_refusal_of_the_branches_is_not_cached(config, aws, clock) -> None:
    answers: list[list[str] | Exception] = [DashboardError("GitHub's rate limit"), ["master"]]

    def branches(repository: str) -> list[str]:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    board = Dashboard(config, aws, clock, FakeProcesses(), github=fake_github, branches=branches)
    with pytest.raises(DashboardError, match="rate limit"):
        board.branches()
    assert board.branches() == {"branches": ["master"]}


def test_a_refusal_of_the_branches_still_plans_master_and_a_hash(config, aws, clock) -> None:
    def branches(repository: str) -> list[str]:
        raise DashboardError("GitHub does not answer for the branches")

    board = Dashboard(config, aws, clock, FakeProcesses(), github=fake_github, branches=branches)
    with pytest.raises(DashboardError):
        board.branches()
    assert board.plan_launch(launch_form(commit=""))["commit"] == MASTER_HEAD
    assert board.plan_launch(launch_form(commit=COMMIT[:7]))["commit"] == COMMIT


def branch_github(repository: str, ref: str) -> str:
    return BRANCH_HEAD if ref == BRANCH else fake_github(repository, ref)


def test_a_launch_of_a_branch_plans_its_head(config, aws, clock) -> None:
    board = Dashboard(config, aws, clock, FakeProcesses(), github=branch_github)
    plan = board.plan_launch(launch_form(commit="", branch=BRANCH))
    assert (plan["commit"], plan["branch"], plan["commit_given"]) == (BRANCH_HEAD, BRANCH, False)


def test_a_commit_given_overrides_the_branch(config, aws, clock) -> None:
    board = Dashboard(config, aws, clock, FakeProcesses(), github=branch_github)
    plan = board.plan_launch(launch_form(commit=COMMIT, branch=BRANCH))
    assert (plan["commit"], plan["commit_given"]) == (COMMIT, True)


def test_an_empty_branch_is_master(board) -> None:
    plan = board.plan_launch(launch_form(commit="", branch=" "))
    assert (plan["commit"], plan["branch"]) == (MASTER_HEAD, "master")


@pytest.mark.parametrize("branch", ["a b", "../master", "feat//x", "-x;y", 7.5])
def test_a_launch_refuses_what_is_no_branch_name(board, branch) -> None:
    with pytest.raises(DashboardError, match="is not a branch name"):
        board.plan_launch(launch_form(commit="", branch=branch))


def test_branch_order_puts_master_first_once() -> None:
    assert branch_order(["b", "master", "a", "b"]) == ["master", "a", "b"]
    assert branch_order(["b", "a"]) == ["a", "b"]


# launching


def test_a_confirmed_plan_launches_as_cloud_run_does(board, aws, clock) -> None:
    plan = board.plan_launch(launch_form(relaunches=0))
    assert plan["offers"][0]["description"].startswith("g6.xlarge in us-east-1a")
    assert plan["reservation"]["usd"] == pytest.approx((9 + 1 / 6) * (0.66 + 0.015959), abs=1e-4)
    assert plan["month"] == {
        "counted_usd": 0,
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
    assert board.run_states.get(RUN_ID) == {"relaunches": 0, "used": 0}


# runs of an Auto Scaling group


GROUP = f"go3d-training-{RUN_ID}"
FIRST_LINE = host_line("12:03:00", f"run {RUN_ID} of commit {COMMIT}, promotion-loop --size 7")


def group_run(aws: BucketAws, board: Dashboard, log: str | None = None, **changes: Any) -> None:
    """A group run of 3 relaunches, with its log and its group, but no host."""
    of_group = {"group": GROUP, "instance_type": None, "availability_zone": None, "relaunches": 3}
    write_ledger(aws, ledger_entry(**{**of_group, **changes}))
    if log is not None:
        aws.objects[LOG] = log
    aws.scaling_groups["us-east-1"] = [
        {
            "AutoScalingGroupName": GROUP,
            "DesiredCapacity": 1,
            "Instances": [],
            "Tags": [{"Key": RUN_TAG, "Value": RUN_ID}],
        }
    ]


def test_a_launch_with_relaunches_starts_a_group(board, aws, clock) -> None:
    aws.prices["us-east-1"] = [("g6.xlarge", "a", "0.5500"), ("g6.xlarge", "b", "0.5600")]
    plan = board.plan_launch(launch_form(relaunches=2))
    # AWS may take the dearer of the two for any host of the run
    assert plan["reservation"]["max_price_usd"] == 0.672
    assert "reserves 6.31 USD" in "\n".join(plan["lines"])
    board.confirm_launch(plan["plan_id"])
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert (job["state"], job["run_id"]) == ("done", RUN_ID), job["error"]
    assert not aws.operations("run-instances")
    [group] = aws.scaling_groups["us-east-1"]
    assert group["AutoScalingGroupName"] == GROUP
    [entry] = ledger_entries([aws.objects[LEDGER]])
    assert entry["reserved_usd"] == pytest.approx(plan["reservation"]["usd"], abs=1e-4)
    # the ledger has the count: an older dashboard, which knows no groups, would act on a state
    assert board.run_states.get(RUN_ID) == {}
    assert entry["relaunches"] == 2
    # the listings of the bucket are read again
    clock.advance(seconds=31)
    [run] = board.runs_view()["runs"]
    assert (run["outcome"], run["group"], run["hosts"]) == ("waiting", GROUP, 0)
    assert run["relaunch"]["allowed"] == 2


def test_the_dashboard_never_relaunches_a_group_run(board, aws, clock) -> None:
    group_run(aws, board, FIRST_LINE + RECLAIMED)
    for _ in range(3):
        clock.advance(hours=2)
        board.watch()
        assert not board.work_once(timeout=0.01)
    run = view(board)
    assert (run["outcome"], run["running"], run["settled"]) == ("waiting", True, False)
    assert (run["relaunch"]["allowed"], run["relaunch"]["used"]) == (3, 0)


def test_a_waiting_group_run_is_settled_only_once_it_ended(board, aws, clock) -> None:
    group_run(aws, board, FIRST_LINE + RECLAIMED)
    clock.advance(hours=2)
    board.watch()
    assert not view(board)["settled"]
    aws.objects[LOG] += "".join(
        [
            host_line("14:10:00", f"run {RUN_ID} of commit {COMMIT}, promotion-loop --size 7"),
            host_line("15:10:00", "done: promotion-loop finished"),
        ]
    )
    clock.advance(hours=2)
    board.watch()
    clock.advance(minutes=1)
    run = view(board)
    assert (run["outcome"], run["settled"], run["hosts"]) == ("done", True, 2)
    assert run["relaunch"]["used"] == 1
    # 12:03:00 to 13:00:40, 14:10 to 15:10, and 10 minutes for each host
    hours = (57 * 60 + 40 + 3600 + 1200) / 3600
    assert run["cost_usd"] == pytest.approx(hours * (0.66 + 0.015959), abs=1e-3)


def test_the_group_of_an_ended_run_is_deleted_before_the_run_is_settled(
    board, aws, clock, capsys
) -> None:
    # the host could not end its group, which would start hosts until the deadline
    group_run(aws, board, FIRST_LINE + host_line("13:10:00", "done: promotion-loop finished"))
    aws.failing |= {("delete-auto-scaling-group", "us-east-1")}
    clock.advance(hours=2)
    board.watch()
    clock.advance(minutes=1)
    assert not view(board)["settled"]
    assert f"the group of {RUN_ID} cannot be deleted" in capsys.readouterr().err
    aws.failing.clear()
    board.watch()
    clock.advance(minutes=1)
    assert view(board)["settled"]
    assert aws.scaling_groups["us-east-1"] == []


LAUNCHED = ("Launching a new EC2 instance: i-0abc", "Successful")
NO_CAPACITY = ("Launching a new EC2 instance.  Status Reason: no capacity", "Failed")
ENDED = ("Terminating EC2 instance: i-0abc", "Successful")


def test_hosts_that_the_log_does_not_have_are_settled_too(board, aws, clock) -> None:
    group_run(aws, board, FIRST_LINE + host_line("13:03:00", "done: promotion-loop finished"))
    # one host in the log, and two more that ended before their first line
    aws.activities = [LAUNCHED, ENDED, NO_CAPACITY, LAUNCHED, LAUNCHED]
    clock.advance(hours=2)
    board.watch()
    clock.advance(minutes=1)
    # an hour and 10 minutes for each of three hosts
    assert view(board)["cost_usd"] == pytest.approx(1.5 * (0.66 + 0.015959), abs=1e-3)


def test_a_run_whose_hosts_never_logged_keeps_its_reservation(board, aws, clock) -> None:
    group_run(aws, board)
    aws.activities = [LAUNCHED]
    clock.advance(hours=10)
    board.watch()
    clock.advance(minutes=1)
    run = view(board)
    assert (run["outcome"], run["final"], run["settled"]) == ("deadline", True, False)
    assert aws.scaling_groups["us-east-1"] == []


def test_a_run_that_never_got_a_host_frees_its_reservation(board, aws, clock) -> None:
    group_run(aws, board)
    aws.activities = [NO_CAPACITY] * 5
    clock.advance(hours=10)
    board.watch()
    clock.advance(minutes=1)
    run = view(board)
    assert run["settled"]
    assert 0 < run["cost_usd"] < 0.12


def test_a_group_run_shows_the_host_it_has(board, aws, clock) -> None:
    group_run(aws, board, FIRST_LINE + RECLAIMED)
    aws.hosts["us-east-1"] = [launched_host(INSTANCE, RUN_ID, "g6.2xlarge")]
    clock.advance(hours=2)
    run = view(board)
    assert (run["outcome"], run["host_state"]) == ("booting", "running")
    assert (run["instance_id"], run["instance_type"]) == (INSTANCE, "g6.2xlarge")


@pytest.mark.parametrize("log", [FIRST_LINE + RECLAIMED, None])
def test_stopping_a_waiting_group_run_deletes_its_group(board, aws, clock, log) -> None:
    group_run(aws, board, log)
    clock.advance(hours=2)
    board.stop(RUN_ID)
    assert aws.scaling_groups["us-east-1"] == []
    clock.advance(minutes=1)
    run = view(board)
    # it ends at once, so that its size is free
    assert (run["outcome"], run["running"], run["final"]) == ("stopped", False, True)
    assert "no host ran" in run["end_line"]


def test_stopping_a_group_run_with_a_host_writes_the_marker(board, aws) -> None:
    group_run(aws, board, FIRST_LINE + SELF_PLAY)
    aws.hosts["us-east-1"] = [launched_host(INSTANCE, RUN_ID)]
    board.stop(RUN_ID)
    assert MARKER in aws.objects
    assert aws.scaling_groups["us-east-1"] != []


def test_the_relaunches_of_a_group_run_are_fixed(board, aws) -> None:
    group_run(aws, board, FIRST_LINE)
    with pytest.raises(DashboardError, match="fixed at its launch"):
        board.set_relaunches(RUN_ID, {"count": 5})


def test_a_refused_plan_launches_nothing(board, aws) -> None:
    with pytest.raises(CloudError, match="per-run limit of 10.00 USD"):
        board.plan_launch(launch_form(hours=16))
    # nor one that would wait for a busy size: the limits are checked as for any other
    aws.hosts["us-west-2"] = [launched_host("i-0running", "20261208T090000Z-7-abcdef0")]
    with pytest.raises(CloudError, match="per-run limit of 10.00 USD"):
        board.plan_launch(launch_form(hours=16))
    assert not aws.operations("run-instances")
    assert LEDGER not in aws.objects


@pytest.mark.parametrize(
    ("form", "problem"),
    [
        (launch_form(commit="main"), "not a commit hash"),
        (launch_form(hours=0), "more than 0"),
        (launch_form(hours="x"), "must be a number"),
        (launch_form(size=6), "must be one of 5, 7, 9, 11, 13"),
        (launch_form(size=15), "must be one of 5, 7, 9, 11, 13"),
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
    assert subnets(aws) == ["subnet-us-east-1a"]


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
        board.run_states.update(RUN_ID, **settings)


PROMOTED = "promoted with more than 55 wins: /opt/go3d/go-3/models/7/2\n"


def launched_script(aws: BucketAws) -> str:
    """The user data of the one host that was launched."""
    [sent] = [
        json.loads(call[call.index("--cli-input-json") + 1])
        for call in aws.operations("run-instances")
    ]
    return str(sent["UserData"])


def test_a_reclaimed_run_is_relaunched_with_its_ledger_entry(board, aws, clock) -> None:
    reclaimed(aws, board, 2)
    clock.advance(hours=1)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    script = launched_script(aws)
    assert f"set -- --size 7 --promotions 2 --bucket {BUCKET}\n" in script
    assert f"COMMIT={COMMIT}\n" in script
    # the run had 4 h and ended 1:00:40 after its launch
    assert f"DEADLINE={int(clock.now.timestamp() + 2.98 * 3600)}\n" in script
    relaunched = "20261209T130000Z-7-be4b25e"
    assert job["run_id"] == relaunched
    assert board.run_states.get(RUN_ID)["relaunched_as"] == relaunched
    assert board.run_states.get(relaunched) == {"relaunches": 2, "used": 1, "parent": RUN_ID}
    # relaunched once only
    clock.advance(minutes=1)
    board.watch()
    assert not board.work_once(timeout=0.01)


def test_a_relaunch_gets_what_its_whole_chain_left_of_the_first_run(board, aws, clock) -> None:
    # the first run had 9 h and 5 promotions; it ran 2 h and promoted one. Its relaunch was
    # launched with all of them again, ran 1:00:40 and promoted two
    first, loop_args = "20261209T090000Z-7-be4b25e", ["--size", "7", "--promotions", "5"]
    write_ledger(
        aws,
        ledger_entry(first, launched_at="2026-12-09T09:00:00Z", loop_args=loop_args),
        ledger_entry(loop_args=loop_args),
    )
    aws.objects[LOG.replace(RUN_ID, first)] = (
        SELF_PLAY
        + PROMOTED
        + host_line("11:00:00", "spot interruption: AWS reclaims the host")
        + host_line("11:00:00", "interrupted: the host shuts down")
    )
    aws.objects[LOG] = SELF_PLAY + PROMOTED + PROMOTED + RECLAIMED
    board.run_states.update(first, relaunches=3, relaunched_as=RUN_ID)
    board.run_states.update(RUN_ID, relaunches=3, used=1, parent=first)
    clock.advance(hours=1)
    board.watch()
    assert board.work_once(timeout=1)
    script = launched_script(aws)
    assert f"set -- --size 7 --promotions 2 --bucket {BUCKET}\n" in script
    assert f"DEADLINE={int(clock.now.timestamp() + 5.98 * 3600)}\n" in script


@pytest.mark.parametrize(
    ("hours", "promoted", "reason"),
    [
        (4, 2, "the 2 promotions of its first launch are done"),
        (1.5, 0, "0.48 h are left of the 1.5 h of its first launch"),
        (1, 0, "0.00 h are left of the 1 h of its first launch"),
    ],
)
def test_a_run_with_nothing_left_to_do_is_not_relaunched(
    board, aws, clock, hours, promoted, reason
) -> None:
    write_ledger(aws, ledger_entry(loop_args=["--size", "7", "--promotions", "2"], hours=hours))
    aws.objects[LOG] = SELF_PLAY + PROMOTED * promoted + RECLAIMED
    board.set_relaunches(RUN_ID, {"count": 2})
    clock.advance(hours=1)
    board.watch()
    assert board.work_once(timeout=1)
    assert aws.operations("run-instances") == []
    [job] = board.jobs_view()["jobs"]
    assert (job["state"], job["run_id"]) == ("done", None)
    assert job["lines"][-1] == f"not relaunched: {reason}"
    relaunch = view(board)["relaunch"]
    assert (relaunch["gave_up"], relaunch["tries"]) == (True, 0)
    assert relaunch["last_error"] == reason
    # decided once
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
    assert board.run_states.get(RUN_ID)["tries"] == 1
    assert len(ledger_entries([aws.objects[LEDGER]])) == 2
    aws.failing.clear()
    aws.hosts.clear()
    clock.advance(minutes=20)
    board.watch()
    assert board.work_once(timeout=1)
    job = board.jobs_view()["jobs"][0]
    assert job["state"] == "done", job["error"]
    assert board.run_states.get(RUN_ID)["relaunched_as"] == "20261209T132000Z-7-be4b25e"


def test_any_failure_of_a_relaunch_counts_as_a_try(board, aws, monkeypatch) -> None:
    reclaimed(aws, board, 1)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("a bug")

    monkeypatch.setattr(dashboard_module.cloud, "plan_run", broken)
    board.watch()
    assert board.work_once(timeout=1)
    settings = board.run_states.get(RUN_ID)
    assert (settings["tries"], settings["last_error"]) == (1, "RuntimeError: a bug")
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "failed"


def test_a_failed_state_read_of_a_relaunch_counts_as_a_try(board, aws, monkeypatch) -> None:
    reclaimed(aws, board, 1)
    board.watch()

    def unreadable(run_id: str) -> dict[str, Any]:
        raise CloudError("aws s3api: AccessDenied")

    monkeypatch.setattr(board.run_states, "get", unreadable)
    assert board.work_once(timeout=1)
    monkeypatch.undo()
    settings = board.run_states.get(RUN_ID)
    assert (settings["tries"], settings["last_error"]) == (1, "aws s3api: AccessDenied")
    assert settings["next_try"] == "2026-12-09T12:20:00Z"
    assert not aws.operations("run-instances")


def test_a_failed_claim_of_a_relaunch_counts_as_a_try(board, aws) -> None:
    reclaimed(aws, board, 1)
    board.watch()

    def denied() -> None:
        raise CloudError("aws s3api: AccessDenied")

    # the claim is the job's first write
    aws.before_put.append(denied)
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert (job["state"], job["error"]) == ("failed", "aws s3api: AccessDenied")
    settings = board.run_states.get(RUN_ID)
    assert (settings["tries"], settings["next_try"]) == (1, "2026-12-09T12:20:00Z")
    assert CLAIM not in aws.objects
    assert not aws.operations("run-instances")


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
        settings = board.run_states.get(RUN_ID)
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
    # every try settled the reservations of its offers at 0
    assert [entry["run_id"] for entry in ledger_entries([aws.objects[LEDGER]])] == [RUN_ID]


def reclaimed_in(aws: BucketAws, board: Dashboard, zone: str, relaunches: int) -> None:
    """A run reclaimed in `zone` of us-west-2, with `relaunches` set."""
    write_ledger(aws, ledger_entry(region="us-west-2", availability_zone=zone))
    aws.objects[LOG] = RECLAIMED
    board.set_relaunches(RUN_ID, {"count": relaunches})


def subnets(aws: BucketAws) -> list[str]:
    calls = aws.operations("run-instances")
    return [json.loads(call[call.index("--cli-input-json") + 1])["SubnetId"] for call in calls]


def test_every_try_of_a_relaunch_leaves_out_the_offer_of_the_reclaim(board, aws, clock) -> None:
    # the reclaimed zone has the best score, at the same price
    three_zones(aws, scores=(9, 8, 8))
    reclaimed_in(aws, board, "us-west-2a", 1)
    aws.failing.add(("run-instances", "us-west-2"))
    board.watch()
    assert board.work_once(timeout=1)
    assert board.run_states.get(RUN_ID)["tries"] == 1
    aws.failing.clear()
    clock.advance(minutes=20)
    board.watch()
    assert board.work_once(timeout=1)
    [job, failed] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    # each try is one fleet request of the zones that are left
    offered = [
        [
            each["SubnetId"]
            for each in json.loads(call[call.index("--cli-input-json") + 1])[
                "LaunchTemplateConfigs"
            ][0]["Overrides"]
        ]
        for call in aws.operations("create-fleet")
    ]
    assert offered == [["subnet-us-west-2b", "subnet-us-west-2c"]] * 2
    left_out = "cloud-run: leaves out g6.xlarge in us-west-2a, which the run was reclaimed from"
    assert left_out in failed["lines"]
    assert left_out in job["lines"]


def test_a_relaunch_of_a_reclaimed_t4_takes_an_l4_of_the_same_zone(board, aws) -> None:
    three_zones(aws)
    aws.prices["us-west-2"] = [("g6.xlarge", "a", "0.1000"), ("g4dn.xlarge", "b", "0.0600")]
    entry = ledger_entry(
        region="us-west-2", availability_zone="us-west-2a", instance_type="g4dn.xlarge"
    )
    write_ledger(aws, entry)
    aws.objects[LOG] = RECLAIMED
    board.set_relaunches(RUN_ID, {"count": 1})
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    [sent] = sent_requests(aws)
    assert (sent["InstanceType"], sent["SubnetId"]) == ("g6.xlarge", "subnet-us-west-2a")


def test_a_relaunch_goes_to_the_reclaimed_offer_if_it_is_the_only_usable_one(board, aws) -> None:
    three_zones(aws)
    aws.prices["us-west-2"] = [("g6.xlarge", "a", "0.0615")]
    reclaimed_in(aws, board, "us-west-2a", 1)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    assert subnets(aws) == ["subnet-us-west-2a"]
    fallback = "cloud-run: only the reclaimed g6.xlarge in us-west-2a is usable: relaunching there"
    assert fallback in job["lines"]


def test_a_launch_that_is_no_relaunch_keeps_the_zone_of_a_reclaimed_run(board, aws) -> None:
    three_zones(aws, scores=(9, 8, 8))
    reclaimed_in(aws, board, "us-west-2a", 0)
    plan = board.plan_launch(launch_form())
    assert [(o["zone"], o["score"]) for o in plan["offers"]] == [
        ("us-west-2a", 9),
        ("us-west-2b", 8),
        ("us-west-2c", 8),
    ]
    assert not any("leaves out" in line for line in plan["lines"])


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


# the run state in the bucket, the relaunch claim and the settlements


def other_board(tmp_path: Path, aws: BucketAws, clock: Clock, name: str = "other") -> Dashboard:
    """A dashboard of another checkout on the same bucket."""
    elsewhere = Config(stack(), tmp_path / name / "runs", tmp_path / name / "models", tmp_path)
    return Dashboard(elsewhere, aws, clock, FakeProcesses(), github=fake_github)


def test_a_restart_elsewhere_keeps_the_migrated_relaunches(board, config, tmp_path, aws, clock):
    config.runs.mkdir(parents=True)
    settings = {RUN_ID: {"relaunches": 3}, "20261209T110000Z-5-local": {"stop_requested_at": "x"}}
    (config.runs / "dashboard.json").write_text(json.dumps(settings))
    write_ledger(aws, ledger_entry(loop_args=["--size", "7", "--promotions", "2"], hours=4))
    aws.objects[LOG] = RECLAIMED
    migrated = Dashboard(config, aws, clock, FakeProcesses(), github=fake_github)
    assert migrated.migrate() == [RUN_ID]
    # the file stays, and the local run's stop stays in it
    assert json.loads((config.runs / "dashboard.json").read_text()) == settings
    assert json.loads(aws.objects[STATE]) == {"relaunches": 3}
    assert not any("-local/" in uri for uri in aws.objects)
    elsewhere = other_board(tmp_path, aws, clock)
    assert view(elsewhere)["relaunch"]["allowed"] == 3
    clock.advance(hours=1)
    elsewhere.watch()
    assert elsewhere.work_once(timeout=1)
    [job] = elsewhere.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    assert elsewhere.run_states.get(RUN_ID)["relaunched_as"] == job["run_id"]


def test_a_migration_leaves_a_state_in_the_bucket_as_it_is(board, config, aws) -> None:
    aws.objects[STATE] = '{"relaunches": 1, "used": 1}\n'
    config.runs.mkdir(parents=True)
    (config.runs / "dashboard.json").write_text(json.dumps({RUN_ID: {"relaunches": 3}}))
    again = Dashboard(config, aws, Clock(), FakeProcesses())
    assert again.migrate() == []
    assert aws.objects[STATE] == '{"relaunches": 1, "used": 1}\n'


def test_a_state_that_appears_while_it_is_migrated_is_kept(board, config, aws) -> None:
    config.runs.mkdir(parents=True)
    (config.runs / "dashboard.json").write_text(json.dumps({RUN_ID: {"relaunches": 3}}))
    aws.before_put.append(lambda: aws.objects.update({STATE: '{"relaunches": 1}\n'}))
    again = Dashboard(config, aws, Clock(), FakeProcesses())
    assert again.migrate() == []
    assert json.loads(aws.objects[STATE]) == {"relaunches": 1}


def test_an_update_of_the_run_state_is_seen_at_once(board, aws) -> None:
    assert board.run_states.get(RUN_ID) == {}
    board.run_states.update(RUN_ID, relaunches=2)
    calls = len(aws.calls)
    assert board.run_states.get(RUN_ID) == {"relaunches": 2}
    # the listing is read again, the state this dashboard wrote is not
    assert [call[1] for call in aws.calls[calls:]] == ["list-objects-v2"]


def test_concurrent_updates_of_a_run_state_keep_both(board, aws) -> None:
    board.run_states.update(RUN_ID, relaunches=2)
    # another dashboard writes between this one's read and its write
    other = '{"relaunches": 2, "tries": 1}\n'
    aws.before_put.append(lambda: aws.objects.update({STATE: other}))
    assert board.run_states.update(RUN_ID, used=1) == {"relaunches": 2, "tries": 1, "used": 1}
    assert json.loads(aws.objects[STATE]) == {"relaunches": 2, "tries": 1, "used": 1}


def test_a_run_state_that_is_not_an_object_is_refused(board, aws) -> None:

    aws.objects[STATE] = "[1]"
    with pytest.raises(CloudError, match="not a JSON object"):
        board.run_states.get(RUN_ID)
    with pytest.raises(CloudError, match="not a JSON object"):
        board.run_states.update(RUN_ID, relaunches=1)
    assert aws.objects[STATE] == "[1]"


def test_two_machines_on_the_same_runs_path_relaunch_a_run_once(
    config, aws, clock, monkeypatch
) -> None:
    def on(machine: str) -> Dashboard:
        monkeypatch.setattr(dashboard_module.socket, "gethostname", lambda: machine)
        return Dashboard(config, aws, clock, FakeProcesses(), github=fake_github)

    first, second = on("machine-a"), on("machine-b")
    reclaimed(aws, first, 2)
    clock.advance(hours=1)
    first.watch()
    second.watch()
    assert first.work_once(timeout=1)
    assert second.work_once(timeout=1)
    [won] = first.jobs_view()["jobs"]
    [lost] = second.jobs_view()["jobs"]
    assert won["state"] == "done", won["error"]
    assert "claimed by another dashboard" in lost["error"]
    assert len(aws.operations("run-instances")) == 1


def test_two_dashboards_relaunch_a_reclaimed_run_once(board, tmp_path, aws, clock) -> None:
    reclaimed(aws, board, 2)
    other = other_board(tmp_path, aws, clock)
    clock.advance(hours=1)
    board.watch()
    other.watch()
    assert board.work_once(timeout=1)
    assert other.work_once(timeout=1)
    [won] = board.jobs_view()["jobs"]
    [lost] = other.jobs_view()["jobs"]
    assert won["state"] == "done", won["error"]
    assert lost["state"] == "failed"
    assert "claimed by another dashboard" in lost["error"]
    assert "claimed by another dashboard" in lost["lines"][-1]
    assert len(aws.operations("run-instances")) == 1
    assert [entry["run_id"] for entry in ledger_entries([aws.objects[LEDGER]])] == [
        RUN_ID,
        won["run_id"],
    ]
    # the loser does not count a try, and does not try again
    assert "tries" not in other.run_states.get(RUN_ID)
    clock.advance(minutes=1)
    other.watch()
    assert not other.work_once(timeout=0.01)


def test_the_claim_names_the_dashboard_and_is_created_only_if_there_is_none(board, aws, clock):
    reclaimed(aws, board, 1)
    board.watch()
    assert board.work_once(timeout=1)
    claim = json.loads(aws.objects[CLAIM])
    assert claim["dashboard"].endswith(str(board.config.runs.resolve()))
    assert claim["tried_at"] == "2026-12-09T12:00:00Z"
    [write] = aws.puts(CLAIM)
    assert write[write.index("--if-none-match") + 1] == "*"
    # the claim comes before anything is spent
    first_claim = next(i for i, call in enumerate(aws.calls) if call in aws.puts(CLAIM))
    assert first_claim < aws.calls.index(aws.operations("describe-regions")[0])


def claimed(aws: BucketAws, dashboard: str, tried_at: str) -> None:
    aws.objects[CLAIM] = json.dumps({"dashboard": dashboard, "tried_at": tried_at}) + "\n"


@pytest.mark.parametrize(("minutes", "taken_over"), [(41, True), (39, False)])
def test_a_claim_its_holder_left_for_40_minutes_is_taken_over(
    board, aws, clock, minutes, taken_over
):
    reclaimed(aws, board, 1)
    # the claim of a dashboard that is gone, refreshed at 12:00
    claimed(aws, "gone:/runs", "2026-12-09T12:00:00Z")
    clock.advance(minutes=minutes)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    if taken_over:
        assert job["state"] == "done", job["error"]
        assert json.loads(aws.objects[CLAIM])["dashboard"] == board.launches.owner
        assert len(aws.operations("run-instances")) == 1
    else:
        assert "claimed by another dashboard (gone:/runs)" in job["error"]
        assert json.loads(aws.objects[CLAIM])["dashboard"] == "gone:/runs"
        assert not aws.operations("run-instances")
        assert "tries" not in board.run_states.get(RUN_ID)


def test_a_claim_held_elsewhere_is_tried_again_once_it_is_stale(board, aws, clock) -> None:
    reclaimed(aws, board, 1)
    claimed(aws, "other:/runs", "2026-12-09T12:00:00Z")
    board.watch()
    assert board.work_once(timeout=1)
    # not again while the claim is live, without another job
    clock.advance(minutes=40)
    board.watch()
    assert not board.work_once(timeout=0.01)
    # its holder is gone: the claim is taken over
    clock.advance(minutes=1)
    board.watch()
    assert board.work_once(timeout=1)
    job = board.jobs_view()["jobs"][0]
    assert job["state"] == "done", job["error"]


def test_the_holder_refreshes_its_claim_on_every_try(board, tmp_path, aws, clock) -> None:
    reclaimed(aws, board, 1)
    aws.failing |= {("run-instances", region) for region in REGIONS}
    board.watch()
    assert board.work_once(timeout=1)
    assert json.loads(aws.objects[CLAIM])["tried_at"] == "2026-12-09T12:00:00Z"
    clock.advance(minutes=20)
    board.watch()
    assert board.work_once(timeout=1)
    assert json.loads(aws.objects[CLAIM])["tried_at"] == "2026-12-09T12:20:00Z"
    # a live holder is never displaced: another dashboard finds the claim fresh
    other = other_board(tmp_path, aws, clock)
    clock.advance(minutes=39)
    assert board.run_states.get(RUN_ID)["tries"] == 2
    other.watch()
    assert other.work_once(timeout=1)
    assert "claimed by another dashboard" in other.jobs_view()["jobs"][0]["error"]


def test_a_settled_run_costs_its_elapsed_time_at_its_max_price(board, aws, clock) -> None:
    # 2 h at a spot price of 0.10 and a max price of 0.12, with 0.01 overhead
    prices = {"spot_price_usd": 0.10, "max_price_usd": 0.12, "overhead_usd_per_hour": 0.01}
    write_ledger(aws, ledger_entry(**prices))
    aws.objects[LOG] = host_line("14:00:00", "done: promotion-loop finished")
    clock.advance(hours=3)
    assert view(board)["cost_usd"] == pytest.approx(0.26)
    board.watch()
    assert json.loads(aws.objects[LEDGER].splitlines()[-1])["settled_usd"] == 0.26
    clock.advance(seconds=31)
    run = view(board)
    assert (run["cost_usd"], run["settled"]) == (0.26, True)


def test_a_dashboard_restarted_on_its_runs_goes_on_with_its_claim(board, config, aws, clock):
    reclaimed(aws, board, 1)
    aws.failing |= {("run-instances", region) for region in REGIONS}
    board.watch()
    assert board.work_once(timeout=1)
    aws.failing.clear()
    clock.advance(minutes=20)
    again = Dashboard(config, aws, clock, FakeProcesses(), github=fake_github)
    again.watch()
    assert again.work_once(timeout=1)
    job = again.jobs_view()["jobs"][0]
    assert job["state"] == "done", job["error"]


def test_the_watcher_settles_an_ended_run_once_with_the_cost_the_page_shows(board, aws, clock):
    write_ledger(aws, ledger_entry())
    aws.objects[LOG] = RECLAIMED
    clock.advance(hours=1)
    cost = view(board)["cost_usd"]
    # until 13:00:40, the last line of its log
    assert cost == pytest.approx((1 + 40 / 3600) * (0.66 + 0.015959))
    board.watch()
    lines = aws.objects[LEDGER].splitlines()
    assert json.loads(lines[-1]) == {
        "run_id": RUN_ID,
        "settled_usd": round(cost, 4),
        "settled_at": "2026-12-09T13:00:00Z",
    }
    # watched again, before and after the listing of the ledger is read again
    board.watch()
    clock.advance(seconds=31)
    board.watch()
    assert len(aws.objects[LEDGER].splitlines()) == 2
    run = view(board)
    assert (run["cost_usd"], run["settled"]) == (round(cost, 4), True)
    month = board.month()
    assert month["counted_usd"] == pytest.approx(round(cost, 4))
    assert month["remaining_usd"] == pytest.approx(30 - round(cost, 4))


def test_two_dashboards_settle_a_run_once(board, tmp_path, aws, clock) -> None:
    write_ledger(aws, ledger_entry())
    aws.objects[LOG] = RECLAIMED
    other = other_board(tmp_path, aws, clock)
    board.runs_view()
    other.runs_view()
    board.watch()
    other.watch()
    assert len([line for line in aws.objects[LEDGER].splitlines() if "settled_usd" in line]) == 1


@pytest.mark.parametrize(
    ("log", "host"),
    [
        # running
        (host_line("12:05:00", "promotion-loop") + SELF_PLAY, "running"),
        # gone without a last line before its deadline: its end may still show up
        (host_line("12:05:00", "promotion-loop") + SELF_PLAY, None),
        # gone without a log before its deadline, which a slow host lookup can look like
        (None, None),
    ],
)
def test_a_run_whose_end_is_not_final_is_not_settled(board, aws, clock, log, host) -> None:
    write_ledger(aws, ledger_entry())
    if log is not None:
        aws.objects[LOG] = log
    if host is not None:
        aws.hosts["us-east-1"] = [launched_host(INSTANCE, RUN_ID)]
    clock.advance(hours=1)
    board.watch()
    assert len(aws.objects[LEDGER].splitlines()) == 1


def test_a_run_gone_without_a_log_is_settled_after_its_deadline(board, aws, clock) -> None:
    write_ledger(aws, ledger_entry(hours=1))
    clock.advance(hours=2)
    assert view(board)["outcome"] == "failed"
    board.watch()
    settled = json.loads(aws.objects[LEDGER].splitlines()[-1])
    # until its termination by the schedule, 10 minutes after the deadline
    assert settled["settled_usd"] == pytest.approx((1 + 1 / 6) * (0.66 + 0.015959), abs=1e-4)


def test_a_run_launched_in_an_earlier_month_is_settled_in_that_ledger(board, aws, clock) -> None:
    november = f"s3://{BUCKET}/training/ledger/2026-11.jsonl"
    late = "20261130T230000Z-7-be4b25e"
    aws.objects[november] = (
        json.dumps(ledger_entry(late, launched_at="2026-11-30T23:00:00Z", hours=1)) + "\n"
    )
    aws.objects[f"s3://{BUCKET}/training/logs/{late}.log"] = host_line(
        "00:00:00", "done: promotion-loop finished"
    ).replace("2026-12-09", "2026-12-01")
    board.watch()
    assert json.loads(aws.objects[november].splitlines()[-1])["run_id"] == late
    assert LEDGER not in aws.objects


# one host per size, and the queue of the launches of a busy size

NINE = "20261209T100000Z-9-abcdef0"
QUEUE = f"s3://{BUCKET}/training/control/queue.json"


def nine_busy(aws: BucketAws) -> None:
    """A host of size 9 runs; size 9 has its generation 0."""
    aws.objects[generation_zero(BUCKET, 9)] = "model"
    aws.hosts["us-west-2"] = [launched_host("i-0nine", NINE)]


def nine_ends(aws: BucketAws, clock: Clock) -> None:
    """The host of size 9 is gone, and the host listings are read again."""
    aws.hosts.pop("us-west-2", None)
    clock.advance(seconds=31)


def queued(board: Dashboard, **changes: Any) -> dict[str, Any]:
    """Plan and confirm a launch of size 9, which waits for the host of size 9."""
    plan = board.plan_launch(launch_form(size=9, **changes))
    assert plan["queued_behind"] is not None
    return board.confirm_launch(plan["plan_id"])


def waiting(board: Dashboard) -> list[dict[str, Any]]:
    return [job for job in board.jobs_view()["jobs"] if job["state"] == "waiting"]


def started_jobs(board: Dashboard) -> list[dict[str, Any]]:
    return [job for job in board.jobs_view()["jobs"] if job["state"] != "waiting"]


def sent_requests(aws: BucketAws) -> list[dict[str, Any]]:
    return [
        json.loads(call[call.index("--cli-input-json") + 1])
        for call in aws.operations("run-instances")
    ]


def change_prices(aws: BucketAws, by: float) -> None:
    for region in REGIONS:
        aws.prices[region] = [
            (name, zone, f"{float(price) + by:.4f}") for name, zone, price in aws.prices[region]
        ]


def test_a_host_of_another_size_does_not_hold_up_a_launch(board, aws) -> None:
    nine_busy(aws)
    plan = board.plan_launch(launch_form())
    assert plan["queued_behind"] is None
    assert board.confirm_launch(plan["plan_id"])["state"] == "queued"
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert (job["state"], job["run_id"]) == ("done", RUN_ID), job["error"]
    assert len(aws.operations("run-instances")) == 1


def test_a_launch_of_a_busy_size_is_queued_behind_its_run(board, aws) -> None:
    nine_busy(aws)
    plan = board.plan_launch(launch_form(size=9, relaunches=2))
    assert plan["offers"]
    assert plan["commit_given"] is True
    assert f"training host i-0nine (g4dn.xlarge in us-west-2, run {NINE})" in plan["queued_behind"]
    entry = board.confirm_launch(plan["plan_id"])
    assert (entry["state"], entry["size"]) == ("waiting", 9)
    [shown] = waiting(board)
    assert (shown["queue_id"], shown["queued_at"]) == (entry["queue_id"], "2026-12-09T12:00:00Z")
    assert shown["description"] == f"queued launch of size 9 for 9 h ({COMMIT})"
    assert not board.work_once(timeout=0.01)
    assert not aws.operations("run-instances")
    assert json.loads(aws.objects[QUEUE])["entries"] == [
        {
            "queue_id": entry["queue_id"],
            "size": 9,
            "hours": 9,
            "loop_args": ["--size", "9", "--promotions", "1"],
            "commit": COMMIT,
            "commit_given": True,
            "branch": "master",
            "max_price_usd": None,
            "host_choice": None,
            "relaunches": 2,
            "reserved_usd": plan["highest_reservation_usd"],
            "queued_at": "2026-12-09T12:00:00Z",
            "queued_behind": plan["queued_behind"],
        }
    ]


def test_a_queued_launch_starts_once_the_host_of_its_size_has_ended(board, aws, clock) -> None:
    nine_busy(aws)
    queued(board, relaunches=2)
    board.watch()
    assert not board.work_once(timeout=0.01)
    nine_ends(aws, clock)
    board.watch()
    assert waiting(board) == []
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    assert job["run_id"] == "20261209T120031Z-9-be4b25e"
    # the commit given, not master's head, for each host of the group
    [template] = aws.templates.values()
    script = base64.b64decode(template["UserData"]).decode()
    assert f"COMMIT={COMMIT}\n" in script
    assert "MAX_HOSTS=3\n" in script
    assert ledger_entries([aws.objects[LEDGER]])[-1]["relaunches"] == 2
    assert json.loads(aws.objects[QUEUE])["entries"] == []
    clock.advance(minutes=11)
    board.watch()
    assert not board.work_once(timeout=0.01)


def test_a_queued_launch_that_fails_to_start_is_a_failed_job_and_leaves_the_queue(
    board, aws, clock
) -> None:
    nine_busy(aws)
    queued(board)
    nine_ends(aws, clock)
    aws.failing |= {("run-instances", region) for region in REGIONS}
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "failed"
    assert "every launch failed" in job["error"]
    clock.advance(minutes=11)
    board.watch()
    assert not board.work_once(timeout=0.01)
    assert waiting(board) == []


def test_a_queued_launch_that_got_cheaper_starts(board, aws, clock) -> None:
    nine_busy(aws)
    entry = queued(board)
    # the dearest offer shown, the T4 at 0.70 USD/h, not the first one
    assert entry["reserved_usd"] == pytest.approx((9 + 1 / 6) * (0.84 + 0.015959), abs=1e-4)
    nine_ends(aws, clock)
    change_prices(aws, -0.05)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    [sent] = sent_requests(aws)
    assert sent["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"] == "0.6000"


def test_a_queued_launch_tries_every_l4_shown_before_the_t4_after_a_price_rise(
    board, aws, clock
) -> None:
    # an L4 costs more per hour than the T4 and less per game: a cap at the first offer's
    # reservation dropped every L4 as soon as its price rose, and kept the T4
    nine_busy(aws)
    aws.prices = {
        "eu-central-1": [("g6.xlarge", "a", "0.1100"), ("g6.xlarge", "b", "0.1200")],
        "us-east-1": [("g4dn.xlarge", "a", "0.0600")],
        "us-west-2": [],
    }
    queued(board)
    nine_ends(aws, clock)
    aws.prices["eu-central-1"] = [("g6.xlarge", "a", "0.1101"), ("g6.xlarge", "b", "0.1200")]
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    [fleet] = fleets(aws)
    overrides = fleet["LaunchTemplateConfigs"][0]["Overrides"]
    assert [(o["InstanceType"], o["SubnetId"]) for o in overrides] == [
        ("g6.xlarge", "subnet-eu-central-1a"),
        ("g6.xlarge", "subnet-eu-central-1b"),
    ]


def test_a_queued_launch_dearer_than_every_offer_shown_does_not_start(board, aws, clock) -> None:
    nine_busy(aws)
    queued(board)
    nine_ends(aws, clock)
    change_prices(aws, 0.2)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "failed"
    assert "is above the highest one confirmed, 7.85 USD" in job["error"]
    assert not aws.operations("run-instances")
    assert waiting(board) == []


def test_a_queued_launch_over_the_limit_at_its_start_does_not_start(board, aws, clock) -> None:
    nine_busy(aws)
    queued(board)
    # the month moved on while it waited
    write_ledger(aws, ledger_entry("20261209T110000Z-5-abcdef0", reserved_usd=25.0))
    nine_ends(aws, clock)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = started_jobs(board)
    assert job["state"] == "failed"
    assert "over the monthly limit of 30.00 USD" in job["error"]
    assert not aws.operations("run-instances")
    assert waiting(board) == []


def test_a_queued_launch_waits_for_the_relaunch_of_its_size(board, aws, clock) -> None:
    reclaimed(aws, board, 1)
    clock.advance(hours=1)
    plan = board.plan_launch(launch_form())
    assert plan["queued_behind"] == f"the relaunch of {RUN_ID}"
    board.confirm_launch(plan["plan_id"])
    board.watch()
    assert board.work_once(timeout=1)
    [entry, relaunch] = board.jobs_view()["jobs"]
    assert (entry["state"], relaunch["kind"], relaunch["state"]) == ("waiting", "relaunch", "done")
    relaunched = relaunch["run_id"]
    aws.hosts["us-east-1"] = [launched_host(INSTANCE, relaunched)]
    clock.advance(seconds=31)
    board.watch()
    assert not board.work_once(timeout=0.01)
    assert len(waiting(board)) == 1
    # the relaunched host ends
    log = f"s3://{BUCKET}/training/logs/{relaunched}.log"
    aws.objects[log] = host_line("14:00:00", "done: promotion-loop finished")
    aws.hosts.clear()
    clock.advance(seconds=31)
    board.watch()
    assert board.work_once(timeout=1)
    job = board.jobs_view()["jobs"][0]
    assert (job["kind"], job["state"]) == ("launch", "done"), job["error"]
    assert waiting(board) == []


def test_a_queued_launch_without_a_commit_starts_master_as_github_has_it_then(
    config, aws, clock
) -> None:
    heads = {"master": MASTER_HEAD}

    def github(repository: str, ref: str) -> str:
        if ref not in heads:
            raise DashboardError(f"GitHub does not answer for {ref}: timed out")
        return heads[ref]

    board = Dashboard(config, aws, clock, FakeProcesses(), github=github)
    nine_busy(aws)
    entry = queued(board, commit="")
    assert entry["description"] == "queued launch of size 9 for 9 h (master at its start)"
    nine_ends(aws, clock)
    heads.clear()
    board.watch()
    # GitHub unreachable: it stays queued, and is tried again on the next pass
    assert not board.work_once(timeout=0.01)
    assert len(waiting(board)) == 1
    moved = "0123456789abcdef0123456789abcdef01234567"
    heads["master"] = moved
    clock.advance(minutes=1)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    assert job["run_id"].endswith("-9-0123456")
    [sent] = sent_requests(aws)
    assert f"COMMIT={moved}\n" in sent["UserData"]


def test_a_queued_launch_of_a_branch_starts_its_head_as_github_has_it_then(
    config, aws, clock
) -> None:
    heads = {"master": MASTER_HEAD, BRANCH: COMMIT}

    def github(repository: str, ref: str) -> str:
        return heads[ref]

    board = Dashboard(config, aws, clock, FakeProcesses(), github=github)
    nine_busy(aws)
    entry = queued(board, commit="", branch=BRANCH)
    assert entry["description"] == f"queued launch of size 9 for 9 h ({BRANCH} at its start)"
    stored = json.loads(aws.objects[f"s3://{BUCKET}/training/control/queue.json"])
    assert [e["branch"] for e in stored["entries"]] == [BRANCH]
    nine_ends(aws, clock)
    heads[BRANCH] = BRANCH_HEAD
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    [sent] = sent_requests(aws)
    assert f"COMMIT={BRANCH_HEAD}\n" in sent["UserData"]


def test_a_queued_launch_with_a_hash_stays_pinned_to_it(config, aws, clock) -> None:
    heads = {"master": MASTER_HEAD, BRANCH: BRANCH_HEAD, COMMIT: COMMIT}

    def github(repository: str, ref: str) -> str:
        return heads[ref]

    board = Dashboard(config, aws, clock, FakeProcesses(), github=github)
    nine_busy(aws)
    entry = queued(board, commit=COMMIT, branch=BRANCH)
    assert COMMIT in entry["description"]
    nine_ends(aws, clock)
    heads[BRANCH] = MASTER_HEAD
    board.watch()
    assert board.work_once(timeout=1)
    [sent] = sent_requests(aws)
    assert f"COMMIT={COMMIT}\n" in sent["UserData"]


def test_a_queued_entry_without_a_branch_starts_master(board, aws, clock) -> None:
    nine_busy(aws)
    queued(board, commit="")
    key = f"s3://{BUCKET}/training/control/queue.json"
    stored = json.loads(aws.objects[key])
    for entry in stored["entries"]:
        del entry["branch"]
    aws.objects[key] = json.dumps(stored)
    assert waiting(board)[0]["description"].endswith("(master at its start)")
    nine_ends(aws, clock)
    board.watch()
    assert board.work_once(timeout=1)
    [sent] = sent_requests(aws)
    assert f"COMMIT={MASTER_HEAD}\n" in sent["UserData"]


def test_two_dashboards_start_a_queued_launch_once(board, tmp_path, aws, clock) -> None:
    other = other_board(tmp_path, aws, clock)
    nine_busy(aws)
    queued(board)
    nine_ends(aws, clock)
    # both see the size free
    assert len(waiting(other)) == 1
    board.watch()
    other.watch()
    assert board.work_once(timeout=1)
    assert not other.work_once(timeout=0.01)
    assert started_jobs(other) == []
    assert len(aws.operations("run-instances")) == 1
    clock.advance(seconds=31)
    assert waiting(other) == []


def test_the_oldest_queued_launch_of_a_size_starts_first(board, aws, clock) -> None:
    nine_busy(aws)
    queued(board, hours=4)
    later = queued(board, hours=5)
    nine_ends(aws, clock)
    # a launch planned before the watcher took the queue's next is queued behind it
    plan = board.plan_launch(launch_form(size=9, hours=6))
    assert plan["queued_behind"] == "2 queued launches of size 9"
    board.watch()
    assert board.work_once(timeout=1)
    [left] = waiting(board)
    assert left["queue_id"] == later["queue_id"]
    [job] = started_jobs(board)
    assert job["description"] == f"queued launch of size 9 for 4 h ({COMMIT})"
    assert job["state"] == "done", job["error"]


def test_a_plan_just_after_a_queued_start_of_its_size_names_that_start(board, aws, clock):
    nine_busy(aws)
    queued(board)
    nine_ends(aws, clock)
    board.watch()
    plan = board.plan_launch(launch_form(size=9))
    assert plan["queued_behind"] == "the queued launch of size 9 started at 2026-12-09T12:00:31Z"


def test_an_active_job_of_the_dashboard_holds_up_a_queued_start(board, aws, clock) -> None:
    nine_busy(aws)
    queued(board)
    other = board.plan_launch(launch_form())
    board.confirm_launch(other["plan_id"])
    nine_ends(aws, clock)
    board.watch()
    assert len(waiting(board)) == 1
    assert board.work_once(timeout=1)
    board.watch()
    assert waiting(board) == []
    assert board.work_once(timeout=1)
    assert [job["state"] for job in board.jobs_view()["jobs"]] == ["done", "done"]


def test_a_relaunch_that_waits_for_its_next_try_holds_up_a_queued_launch(board, aws, clock):
    reclaimed(aws, board, 1, next_try="2026-12-09T14:00:00Z", tries=1)
    clock.advance(hours=1)
    plan = board.plan_launch(launch_form())
    assert plan["queued_behind"] == f"the relaunch of {RUN_ID}"
    board.confirm_launch(plan["plan_id"])
    board.watch()
    assert not board.work_once(timeout=0.01)
    assert len(waiting(board)) == 1


def test_a_running_run_of_the_size_holds_up_a_queued_start_while_its_host_is_unlisted(
    board, aws, clock
) -> None:
    nine = "20261209T110000Z-9-be4b25e"
    loop_args = ["--size", "9", "--promotions", "1"]
    write_ledger(aws, ledger_entry(nine, launched_at="2026-12-09T11:00:00Z", loop_args=loop_args))
    aws.objects[f"s3://{BUCKET}/training/logs/{nine}.log"] = host_line("11:05:00", "promotion-loop")
    aws.objects[generation_zero(BUCKET, 9)] = "model"
    aws.hosts["us-east-1"] = [launched_host("i-0nine", nine)]
    queued(board)
    # the host listing of the page still has its host; the listing of every region has not
    aws.hosts.clear()
    board.watch()
    assert not board.work_once(timeout=0.01)
    assert len(waiting(board)) == 1


def test_a_start_of_a_size_holds_up_the_next_of_the_size_for_a_while(board, clock) -> None:
    queue = board.launches.launch_queue
    first, second, other = ({"queue_id": q, "size": s} for q, s in (("a", 9), ("b", 9), ("c", 7)))
    for entry in (first, second, other):
        queue.add(entry)
    # not the oldest of its size
    assert queue.take("b", clock.now, QUEUE_START_GUARD) is None
    assert queue.take("a", clock.now, QUEUE_START_GUARD) == first
    assert queue.take("c", clock.now, QUEUE_START_GUARD) == other
    clock.advance(minutes=9)
    assert queue.take("b", clock.now, QUEUE_START_GUARD) is None
    clock.advance(minutes=1)
    assert queue.take("b", clock.now, QUEUE_START_GUARD) == second
    assert queue.entries() == []


def test_two_dashboards_that_queue_at_once_keep_both_entries(board, tmp_path, aws, clock) -> None:
    other = other_board(tmp_path, aws, clock)
    nine_busy(aws)
    mine = board.plan_launch(launch_form(size=9))
    theirs = other.plan_launch(launch_form(size=9, hours=4))
    # the other queues between this one's read of the queue and its write
    aws.before_put.append(lambda: other.confirm_launch(theirs["plan_id"]))
    board.confirm_launch(mine["plan_id"])
    assert [entry["hours"] for entry in json.loads(aws.objects[QUEUE])["entries"]] == [4, 9]


def test_a_queued_launch_is_cancelled_on_every_dashboard(board, tmp_path, aws, clock) -> None:
    other = other_board(tmp_path, aws, clock)
    nine_busy(aws)
    entry = queued(board)
    # a second dashboard on the bucket shows it and can cancel it
    [seen] = waiting(other)
    assert seen["queue_id"] == entry["queue_id"]
    assert other.cancel_queued(seen["queue_id"])["queue_id"] == entry["queue_id"]
    assert waiting(other) == []
    clock.advance(seconds=31)
    assert waiting(board) == []
    with pytest.raises(DashboardError, match="not queued"):
        board.cancel_queued(entry["queue_id"])
    nine_ends(aws, clock)
    board.watch()
    assert not board.work_once(timeout=0.01)


def test_a_queued_launch_that_started_cannot_be_cancelled(board, aws, clock) -> None:
    nine_busy(aws)
    entry = queued(board)
    nine_ends(aws, clock)
    board.watch()
    with pytest.raises(DashboardError, match="not queued"):
        board.cancel_queued(entry["queue_id"])


def test_queued_launches_survive_a_restart_of_the_dashboard(board, config, aws, clock) -> None:
    nine_busy(aws)
    entry = queued(board)
    restarted = Dashboard(config, aws, clock, FakeProcesses(), github=fake_github)
    assert [job["queue_id"] for job in waiting(restarted)] == [entry["queue_id"]]
    nine_ends(aws, clock)
    restarted.watch()
    assert restarted.work_once(timeout=1)
    [job] = restarted.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]


@pytest.mark.parametrize(
    "queue", ["[]", '{"entries": [], "started": {"9": "yesterday"}}', '{"entries": 1}']
)
def test_a_broken_queue_leaves_the_watcher_settling(board, aws, clock, queue) -> None:
    write_ledger(aws, ledger_entry())
    aws.objects[LOG] = RECLAIMED
    aws.objects[QUEUE] = queue
    clock.advance(hours=1)
    board.watch()
    assert json.loads(aws.objects[LEDGER].splitlines()[-1])["run_id"] == RUN_ID
    with pytest.raises(CloudError, match="fix it by hand"):
        board.launches.launch_queue.read()


def test_a_queue_that_cannot_be_read_leaves_the_jobs_of_this_dashboard(board, aws, clock):
    plan = board.plan_launch(launch_form())
    board.confirm_launch(plan["plan_id"])
    aws.objects[QUEUE] = "[]"
    clock.advance(seconds=31)
    view = board.jobs_view()
    assert [job["state"] for job in view["jobs"]] == ["queued"]
    assert "queue.json in the model bucket is not a JSON object" in view["queue_error"]


def test_a_launch_of_a_busy_size_is_refused_by_the_worker_if_it_was_not_queued(board, aws) -> None:
    # planned while its size was free, confirmed after a host of the size started elsewhere
    aws.objects[generation_zero(BUCKET, 9)] = "model"
    plan = board.plan_launch(launch_form(size=9))
    board.confirm_launch(plan["plan_id"])
    aws.hosts["us-west-2"] = [launched_host("i-0nine", NINE)]
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "failed"
    assert "training host i-0nine" in job["error"]
    assert not aws.operations("run-instances")


# the spot bid


def bid_request(aws: BucketAws) -> tuple[str, dict[str, Any]]:
    """The max price of the one launch, and its ledger entry."""
    [sent] = sent_requests(aws)
    [entry] = ledger_entries([aws.objects[LEDGER]])
    return sent["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"], entry


def test_a_plan_without_a_bid_reserves_the_price_times_the_factor(board) -> None:
    for form in (launch_form(), launch_form(max_price_usd=""), launch_form(max_price_usd=None)):
        plan = board.plan_launch(form)
        assert plan["max_price_usd"] is None
        assert plan["reservation"]["max_price_usd"] == pytest.approx(0.66)
        assert len(plan["offers"]) == 4


def test_a_plan_with_a_bid_has_the_offers_under_it_reserved_at_the_bid(board, aws) -> None:
    plan = board.plan_launch(launch_form(max_price_usd="0.6"))
    assert plan["max_price_usd"] == 0.6
    assert [offer["price_usd"] for offer in plan["offers"]] == [0.55, 0.56]
    assert plan["reservation"]["max_price_usd"] == 0.6
    assert plan["reservation"]["usd"] == pytest.approx((9 + 1 / 6) * (0.6 + 0.015959), abs=1e-4)
    assert "spot bid 0.6000 USD/h" in "\n".join(plan["lines"])
    board.confirm_launch(plan["plan_id"])
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    max_price, entry = bid_request(aws)
    assert (max_price, entry["max_price_usd"]) == ("0.6000", 0.6)


def test_a_bid_at_an_offer_keeps_it(board) -> None:
    plan = board.plan_launch(launch_form(max_price_usd=0.55))
    assert [offer["price_usd"] for offer in plan["offers"]] == [0.55]


def test_a_bid_under_every_offer_is_refused_and_writes_nothing(board, aws) -> None:
    refusal = "no spot offer at or below the bid of 0.4000 USD/h; the cheapest is 0.5500 USD/h"
    with pytest.raises(CloudError, match=refusal):
        board.plan_launch(launch_form(max_price_usd=0.4))
    assert not aws.operations("run-instances")
    assert LEDGER not in aws.objects


def test_a_bid_over_the_run_limit_is_refused(board, aws) -> None:
    with pytest.raises(CloudError, match="per-run limit of 10.00 USD"):
        board.plan_launch(launch_form(max_price_usd=1.5))
    assert LEDGER not in aws.objects


@pytest.mark.parametrize("bid", ["abc", "0", 0, -1, "-1", "nan", "inf", [0.5], True, False])
def test_a_bid_that_is_no_number_above_0_is_refused(board, aws, bid) -> None:
    with pytest.raises(DashboardError, match=BID_REFUSAL):
        board.plan_launch(launch_form(max_price_usd=bid))
    assert aws.calls == []


def test_a_sub_cent_bid_is_rounded_down(board) -> None:
    plan = board.plan_launch(launch_form(max_price_usd="0.654321"))
    assert plan["max_price_usd"] == 0.6543
    assert plan["reservation"]["max_price_usd"] == 0.6543


def test_a_queued_launch_with_a_bid_starts_at_the_offers_price_then(board, aws, clock) -> None:
    nine_busy(aws)
    entry = queued(board, max_price_usd=0.65)
    assert (
        entry["description"] == f"queued launch of size 9 for 9 h ({COMMIT}), spot bid 0.6500 USD/h"
    )
    assert json.loads(aws.objects[QUEUE])["entries"][0]["max_price_usd"] == 0.65
    nine_ends(aws, clock)
    aws.prices = {
        "eu-central-1": [("g6.xlarge", "a", "0.7000")],
        "us-east-1": [("g6.xlarge", "a", "0.5500")],
        "us-west-2": [("g4dn.xlarge", "a", "0.7000")],
    }
    board.watch()
    assert board.work_once(timeout=1)
    [job] = started_jobs(board)
    assert job["state"] == "done", job["error"]
    max_price, ledger = bid_request(aws)
    assert (max_price, ledger["max_price_usd"], ledger["spot_price_usd"]) == ("0.6500", 0.65, 0.55)


def test_a_queued_launch_with_no_offer_under_its_bid_fails_with_the_refusal(
    board, aws, clock
) -> None:
    nine_busy(aws)
    queued(board, max_price_usd=0.6)
    nine_ends(aws, clock)
    change_prices(aws, 0.1)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = started_jobs(board)
    assert job["state"] == "failed"
    assert "no spot offer at or below the bid of 0.6000 USD/h" in job["error"]
    assert not aws.operations("run-instances")
    assert waiting(board) == []


@pytest.mark.parametrize("bid", ["0.6", 0, -1, 0.65432, True])
def test_a_queued_launch_with_a_bid_no_dashboard_wrote_does_not_start(
    board, aws, clock, bid
) -> None:
    nine_busy(aws)
    queued(board, max_price_usd=0.6)
    stored = json.loads(aws.objects[QUEUE])
    stored["entries"][0]["max_price_usd"] = bid
    aws.objects[QUEUE] = json.dumps(stored)
    nine_ends(aws, clock)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = started_jobs(board)
    assert job["state"] == "failed"
    assert "no valid spot bid" in job["error"]
    assert not aws.operations("run-instances")


def test_a_queued_launch_with_a_bid_and_no_confirmed_reservation_does_not_start(
    board, aws, clock
) -> None:
    nine_busy(aws)
    queued(board, max_price_usd=0.6)
    stored = json.loads(aws.objects[QUEUE])
    del stored["entries"][0]["reserved_usd"]
    aws.objects[QUEUE] = json.dumps(stored)
    nine_ends(aws, clock)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = started_jobs(board)
    assert job["state"] == "failed"
    assert "the queued launch has no confirmed reservation" in job["error"]
    assert not aws.operations("run-instances")


@pytest.mark.parametrize(
    ("max_price", "relaunched_at"),
    # the price times 1.2 is no bid: the relaunch's is that of the price then; 0.95 is a bid
    [(0.66, "0.8400"), (0.95, "0.9500")],
)
def test_a_relaunch_keeps_the_bid_of_the_run(board, aws, clock, max_price, relaunched_at) -> None:
    reclaimed(aws, board, 1)
    entry = ledger_entry(loop_args=["--size", "7", "--promotions", "2"], hours=4)
    write_ledger(aws, {**entry, "max_price_usd": max_price})
    aws.prices = {region: [("g6.xlarge", "a", "0.7000")] for region in REGIONS}
    clock.advance(hours=1)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "done", job["error"]
    [sent] = sent_requests(aws)
    assert sent["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"] == relaunched_at


def test_a_relaunch_takes_up_the_bid_that_an_earlier_one_dropped(board, aws, clock) -> None:
    first, loop_args = "20261209T090000Z-7-be4b25e", ["--size", "7", "--promotions", "2"]
    write_ledger(
        aws,
        ledger_entry(
            first, launched_at="2026-12-09T09:00:00Z", loop_args=loop_args, max_price_usd=0.95
        ),
        ledger_entry(loop_args=loop_args),
    )
    aws.objects[LOG] = RECLAIMED
    board.run_states.update(RUN_ID, relaunches=3, used=1, parent=first)
    aws.objects[LOG.replace(RUN_ID, first)] = host_line("10:00:00", "interrupted: shut down")
    clock.advance(hours=1)
    board.watch()
    assert board.work_once(timeout=1)
    [sent] = sent_requests(aws)
    assert sent["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"] == "0.9500"


def test_a_plan_with_a_gpu_has_its_offers_only_and_the_ledger_keeps_it(board, aws) -> None:
    plan = board.plan_launch(launch_form(host_choice="T4"))
    assert {offer["instance_type"] for offer in plan["offers"]} == {"g4dn.xlarge"}
    assert plan["host_choice"] == "T4"
    board.confirm_launch(plan["plan_id"])
    assert board.work_once(timeout=1)
    assert ledger_entries([aws.objects[LEDGER]])[0]["host_choice"] == "T4"


@pytest.mark.parametrize("choice", ["A100", "g6.xlarge", 4, True])
def test_a_host_that_is_no_gpu_of_the_form_is_refused(board, aws, choice) -> None:
    with pytest.raises(DashboardError, match="the host must be one of L4, T4"):
        board.plan_launch(launch_form(host_choice=choice))
    assert aws.calls == []


def test_a_relaunch_keeps_the_gpu_of_the_run(board, aws, clock) -> None:
    reclaimed(aws, board, 1)
    write_ledger(aws, ledger_entry(host_choice="T4"))
    aws.prices = {
        region: [("g6.xlarge", "a", "0.1000"), ("g4dn.xlarge", "a", "0.5000")] for region in REGIONS
    }
    clock.advance(hours=1)
    board.watch()
    assert board.work_once(timeout=1)
    [sent] = sent_requests(aws)
    assert sent["InstanceType"] == "g4dn.xlarge"


def test_a_queued_launch_keeps_its_gpu(board, aws, clock) -> None:
    nine_busy(aws)
    queued(board, host_choice="T4")
    assert json.loads(aws.objects[QUEUE])["entries"][0]["host_choice"] == "T4"
    nine_ends(aws, clock)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = started_jobs(board)
    assert job["state"] == "done", job["error"]
    [sent] = sent_requests(aws)
    assert sent["InstanceType"] == "g4dn.xlarge"


def test_a_queued_launch_with_a_gpu_no_dashboard_wrote_does_not_start(board, aws, clock) -> None:
    nine_busy(aws)
    queued(board)
    stored = json.loads(aws.objects[QUEUE])
    stored["entries"][0]["host_choice"] = "A100"
    aws.objects[QUEUE] = json.dumps(stored)
    nine_ends(aws, clock)
    board.watch()
    assert board.work_once(timeout=1)
    [job] = started_jobs(board)
    assert "no valid host choice" in job["error"]
    assert not aws.operations("run-instances")


def test_a_relaunch_takes_no_offer_dearer_than_the_bid(board, aws, clock) -> None:
    reclaimed(aws, board, 1)
    write_ledger(aws, ledger_entry(max_price_usd=0.65))
    aws.prices = {region: [("g6.xlarge", "a", "0.7000")] for region in REGIONS}
    clock.advance(hours=1)
    board.watch()
    assert board.work_once(timeout=1)
    assert sent_requests(aws) == []
    error = view(board)["relaunch"]["last_error"]
    assert error.startswith("no spot offer at or below the bid of 0.6500 USD/h")


# local runs


def test_a_local_run_starts_with_its_run_log_and_stops_with_term(board, config, aws) -> None:
    started = board.start_local({"size": 5, "loop_args": "--promotions 1 --device cpu"})
    log = config.runs / "20261209T120000Z-5-local.log"
    assert started == {"run_id": log.stem, "pid": 1001}
    [command] = board.processes.commands
    assert command == [
        sys.executable,
        *("-m", "go3d_training.loop", "--size", "5", "--promotions", "1", "--device", "cpu"),
        *("--bucket", BUCKET, "--log", str(log.resolve())),
    ]
    # its AWS calls go to the stack's region, that of the model bucket
    assert board.processes.environments == [
        {"AWS_REGION": DEFAULT_STACK_REGION, "AWS_DEFAULT_REGION": DEFAULT_STACK_REGION}
    ]
    [run] = board.runs_view()["runs"]
    assert (run["kind"], run["outcome"], run["pid"]) == ("local", "running", 1001)
    with pytest.raises(DashboardError, match="a local run is running already"):
        board.start_local({"size": 7, "loop_args": "--promotions 1"})
    board.stop(log.stem)
    assert board.processes.terminated == [1001]
    # a local run's stop request stays in this checkout, not in the bucket
    saved = json.loads((config.runs / "dashboard.json").read_text())
    assert saved[log.stem] == {"stop_requested_at": "2026-12-09T12:00:00Z"}
    assert not [uri for uri in aws.objects if f"/training/control/{log.stem}/" in uri]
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
    # an AWS CLI that does nothing: the state's pull finds none, and its push writes none
    fake = f"--sbt {shlex.quote(SLEEPER)} --aws true"
    started = board.start_local({"size": 5, "loop_args": f"--promotions 1 {stores} {fake}"})
    log = config.runs / f"{started['run_id']}.log"
    deadline = time.monotonic() + 60
    # the step's line: its time, on a machine with a GPU the load (gpu.FIELD), then the text
    step_line = re.compile(rf"Z (?:{FIELD.pattern} )?step ")
    while not step_line.search(log.read_text() if log.is_file() else ""):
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
    assert "promotion-loop: state: 0 self-play records, 0 interrupted matches" in log.read_text()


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


def test_a_local_start_with_the_bucket_in_its_arguments_is_refused(board) -> None:
    with pytest.raises(DashboardError, match="leave --bucket out"):
        board.start_local({"size": 5, "loop_args": "--promotions 1 --bucket other-bucket"})
    assert board.processes.commands == []


def test_a_local_start_with_the_bot_series_in_its_arguments_is_refused(board) -> None:
    with pytest.raises(DashboardError, match="plays no bot series by itself"):
        board.start_local({"size": 5, "loop_args": "--promotions 1 --bot-series"})
    assert board.processes.commands == []


def test_a_local_run_gets_the_profile_of_the_dashboard(config, aws, clock) -> None:
    profiled = replace(config, stack=replace(config.stack, profile="go3d-admin"))
    board = Dashboard(profiled, aws, clock, FakeProcesses(), github=fake_github)
    board.start_local({"size": 5, "loop_args": "--promotions 1"})
    [environment] = board.processes.environments
    assert environment is not None
    assert environment["AWS_PROFILE"] == "go3d-admin"


# one run per size, local or cloud


def test_a_local_start_of_a_size_whose_cloud_host_runs_is_refused(board, aws) -> None:
    write_ledger(aws, ledger_entry())
    aws.hosts["us-east-1"] = [launched_host(INSTANCE, RUN_ID)]
    named = re.escape(f"size 7 runs in the cloud: run {RUN_ID} (booting, host {INSTANCE})")
    with pytest.raises(DashboardError, match=named):
        board.start_local({"size": 7, "loop_args": "--promotions 1"})
    assert board.processes.commands == []
    # another size starts
    board.start_local({"size": 5, "loop_args": "--promotions 1"})
    assert len(board.processes.commands) == 1


def test_a_cloud_plan_of_a_size_that_runs_locally_is_refused(board, aws) -> None:
    started = board.start_local({"size": 7, "loop_args": "--promotions 1"})
    objects, calls = dict(aws.objects), len(aws.calls)
    with pytest.raises(DashboardError, match=f"size 7 runs locally: {started['run_id']}"):
        board.plan_launch(launch_form())
    # refused, not queued: nothing asked of AWS, nothing written
    assert aws.calls[calls:] == []
    assert aws.objects == objects
    # once the local run has ended, the size plans again
    board.processes.terminate(started["pid"])
    assert board.plan_launch(launch_form())["queued_behind"] is None


def test_a_confirmation_after_a_local_start_of_the_size_is_refused(board, aws) -> None:
    plan = board.plan_launch(launch_form())
    started = board.start_local({"size": 7, "loop_args": "--promotions 1"})
    with pytest.raises(DashboardError, match=f"size 7 runs locally: {started['run_id']}"):
        board.confirm_launch(plan["plan_id"])
    assert not aws.operations("run-instances")


def test_a_launch_whose_size_started_locally_before_its_job_ran_is_refused(board, aws) -> None:
    plan = board.plan_launch(launch_form())
    assert board.confirm_launch(plan["plan_id"])["state"] == "queued"
    started = board.start_local({"size": 7, "loop_args": "--promotions 1"})
    assert board.work_once(timeout=1)
    [job] = board.jobs_view()["jobs"]
    assert job["state"] == "failed"
    assert f"size 7 runs locally: {started['run_id']}" in job["error"]
    assert not aws.operations("run-instances")
    assert LEDGER not in aws.objects


def test_a_relaunch_waits_for_the_local_run_of_its_size(board, aws, clock) -> None:
    reclaimed(aws, board, 2)
    started = board.start_local({"size": 7, "loop_args": "--promotions 1"})
    clock.advance(hours=1)
    board.watch()
    assert not board.work_once(timeout=0.01)
    assert not aws.operations("run-instances")
    board.processes.terminate(started["pid"])
    board.watch()
    assert board.work_once(timeout=1)
    [job] = [job for job in board.jobs_view()["jobs"] if job["kind"] == "relaunch"]
    assert job["state"] == "done", job["error"]
    assert len(aws.operations("run-instances")) == 1


def test_a_queued_launch_waits_for_the_local_run_of_its_size(board, aws, clock) -> None:
    nine_busy(aws)
    queued(board)
    started = board.start_local({"size": 9, "loop_args": "--promotions 1"})
    nine_ends(aws, clock)
    board.watch()
    assert not board.work_once(timeout=0.01)
    assert len(waiting(board)) == 1
    board.processes.terminate(started["pid"])
    board.watch()
    assert waiting(board) == []
    assert board.work_once(timeout=1)


# the public status

STATUS_BUCKET = "go3d-status-1a2b3c4d"


def status_objects(aws: BucketAws) -> dict[str, Any]:
    root = f"s3://{STATUS_BUCKET}/status/"
    return {
        uri[len(root) :]: json.loads(text)
        for uri, text in aws.objects.items()
        if uri.startswith(root)
    }


def test_the_watcher_writes_the_status_of_a_local_run_and_the_month(board, aws, config, clock):
    aws.parameters["/go3d/training/status-bucket"] = STATUS_BUCKET
    write_ledger(aws, ledger_entry())
    started = board.start_local({"size": 5, "loop_args": "--promotions 1"})
    log = config.runs / f"{started['run_id']}.log"
    stage = "promotion-loop: self-play of generation 1, batch 2: x --games 200 --seed 2 --resume"
    log.write_text(f"{log.read_text()}2026-12-09T12:01:00Z {stage}\n")
    log.write_text(f"{log.read_text()}2026-12-09T12:20:00Z 40 of 200 games played\n")
    matches = match_log_path(config.models, 5)
    matches.parent.mkdir(parents=True)
    promoted = {"generation": 1, "promoted": True, "candidate_wins": 58, "games": 100}
    matches.write_text(json.dumps(promoted) + "\n")
    clock.advance(minutes=30)
    board.watch()
    written = status_objects(aws)
    # size 7's latest run is the cloud run, whose host writes its status
    assert sorted(written) == ["5.json", "month.json"]
    assert written["5.json"] == {
        "size": 5,
        "updated": "2026-12-09T12:30:00Z",
        "state": "running",
        "stage": "self-play of generation 1, batch 2",
        "progress": {"done": 40, "total": 200, "unit": "games"},
        "started": "2026-12-09T12:00:00Z",
        "elapsed_seconds": 1800,
        "deadline": None,
        "latest_generation": 1,
        "promotion": {"wins": 58, "games": 100},
    }
    assert written["month.json"] == {
        "month": "2026-12",
        "counted_usd": 6.2,
        "limit_usd": 30.0,
        "as_of": "2026-12-09T12:30:00Z",
    }
    text = json.dumps(written)
    for secret in (started["run_id"], RUN_ID, BUCKET, ACCOUNT, COMMIT[:7], "us-east-1"):
        assert secret not in text


def test_without_a_status_bucket_the_watcher_writes_no_status(board, aws) -> None:
    board.start_local({"size": 5, "loop_args": "--promotions 1"})
    board.watch()
    assert not [uri for uri in aws.objects if "/status/" in uri]


def test_a_status_that_cannot_be_written_leaves_the_watcher_going(board, aws, clock, capsys):
    aws.parameters["/go3d/training/status-bucket"] = STATUS_BUCKET
    write_ledger(aws, ledger_entry(hours=0.5))
    writes = aws.__call__

    def failing(args, stdin=None):
        if f"s3://{STATUS_BUCKET}/" in " ".join(args):
            raise CloudError("aws s3 cp: AccessDenied")
        return writes(args, stdin)

    board.status.aws = failing
    clock.advance(hours=2)
    board.watch()
    assert "the public status (status/month.json) cannot be written: aws s3 cp: AccessDenied" in (
        capsys.readouterr().err
    )
    # the watcher settled the run that ended all the same
    assert ledger_entries([aws.objects[LEDGER]])[0].get("settled_usd") is not None


def test_a_status_write_that_fails_leaves_the_others_written(board, aws, clock, capsys):
    aws.parameters["/go3d/training/status-bucket"] = STATUS_BUCKET
    board.start_local({"size": 5, "loop_args": "--promotions 1"})
    writes = aws.__call__

    def failing(args, stdin=None):
        if f"s3://{STATUS_BUCKET}/status/5.json" in args:
            raise CloudError("aws s3 cp: SlowDown")
        return writes(args, stdin)

    board.status.aws = failing
    board.watch()
    assert "the public status (status/5.json) cannot be written: aws s3 cp: SlowDown" in (
        capsys.readouterr().err
    )
    assert sorted(status_objects(aws)) == ["month.json"]


def test_the_run_state_survives_a_restart_elsewhere(board, tmp_path, aws, clock) -> None:
    board.run_states.update(RUN_ID, relaunches=3)
    elsewhere = Config(stack(), tmp_path / "other" / "runs", tmp_path / "models", tmp_path)
    again = Dashboard(elsewhere, aws, clock, FakeProcesses())
    assert again.run_states.get(RUN_ID) == {"relaunches": 3}
    assert json.loads(aws.objects[STATE]) == {"relaunches": 3}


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


def test_a_queued_launch_is_cancelled_through_the_api(server, board, aws) -> None:
    nine_busy(aws)
    entry = queued(board)
    path = f"/api/queue/{entry['queue_id']}/cancel"
    status, _, body = request(server, "POST", path, {}, POST)
    assert (status, json.loads(body)["queue_id"]) == (200, entry["queue_id"])
    status, _, body = request(server, "POST", path, {}, POST)
    assert status == 400
    assert "not queued" in json.loads(body)["error"]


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


def test_the_bot_series_of_a_size_is_started_through_the_api(server, config) -> None:
    make_model(generation_dir(config.models, 5, 0))
    status, _, body = request(server, "POST", "/api/series/5", {}, POST)
    assert (status, json.loads(body)) == (
        400,
        {"error": "no bot series is offered for size 5"},
    )
    make_model(generation_dir(config.models, 5, 1))
    status, _, body = request(server, "POST", "/api/series/5", {}, POST)
    assert status == 200
    started = json.loads(body)
    assert started["generation"] == 1
    assert len(started["jobs"]) == len(series.BOTS)
    status, _, body = request(server, "GET", "/api/generations")
    sizes = {size["size"]: size for size in json.loads(body)["sizes"]}
    assert sizes[5]["series"]["offer"] == 1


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


def test_the_api_lists_the_branches(server) -> None:
    status, _, body = request(server, "GET", "/api/branches")
    assert (status, json.loads(body)) == (200, {"branches": ["master", BRANCH]})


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
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "dashboard.json").write_text(json.dumps({RUN_ID: {"relaunches": 3}}))
    aws = BucketAws()
    dashboard_module.main(["--port", str(port), "--runs", str(runs)], aws_factory=lambda p: aws)
    assert served == [("127.0.0.1", port)]
    output = capsys.readouterr().out
    assert "queued launches, and relaunches of runs from before 0.8.7, work only while" in output
    assert f"copied the state of {RUN_ID} to the bucket" in output
    assert json.loads(aws.objects[STATE]) == {"relaunches": 3}


def test_main_does_not_start_if_the_state_cannot_be_copied(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        dashboard_module.ThreadingHTTPServer, "serve_forever", lambda self: pytest.fail()
    )
    aws = BucketAws()
    aws.failing.add(("list-objects-v2", DEFAULT_STACK_REGION))
    with pytest.raises(SystemExit, match="cannot copy the run state to the bucket"):
        dashboard_module.main(["--port", "0", "--runs", str(tmp_path / "runs")], lambda p: aws)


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


ensure_front_end = dashboard_module.ensure_front_end


@pytest.fixture(autouse=True)
def no_front_end_build(monkeypatch) -> None:
    """main builds the front end of the checkout if it is stale: not in the tests."""
    monkeypatch.setattr(dashboard_module, "ensure_front_end", lambda *args: None)


def test_the_default_paths_do_not_depend_on_the_working_directory(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    args = dashboard_module._parser().parse_args([])
    root = dashboard_module.REPOSITORY_ROOT
    assert (args.repository, args.runs, args.models) == (root, root / "runs", root / "models")
    assert (root / "build.sbt").is_file()


def test_main_refuses_a_directory_that_is_not_the_checkout(tmp_path) -> None:
    with pytest.raises(SystemExit, match="not the go-3 checkout"):
        dashboard_module.main(["--repository", str(tmp_path), "--runs", str(tmp_path / "runs")])


def make_front_end(tmp_path: Path, *, built: bool) -> Path:
    front_end = tmp_path / "dashboard"
    (front_end / "src").mkdir(parents=True)
    (front_end / "src" / "App.svelte").write_text("app")
    (front_end / "index.html").write_text("page")
    if built:
        (front_end / "dist").mkdir()
        (front_end / "dist" / "index.html").write_text("built")
        later = (front_end / "src" / "App.svelte").stat().st_mtime + 10
        os.utime(front_end / "dist" / "index.html", (later, later))
    return front_end


def test_the_front_end_is_stale_if_missing_or_older_than_its_sources(tmp_path) -> None:
    assert dashboard_module.front_end_stale(make_front_end(tmp_path / "a", built=False))
    current = make_front_end(tmp_path / "b", built=True)
    assert not dashboard_module.front_end_stale(current)
    source = current / "src" / "App.svelte"
    later = (current / "dist" / "index.html").stat().st_mtime + 10
    os.utime(source, (later, later))
    assert dashboard_module.front_end_stale(current)


def test_ensure_front_end_installs_and_builds_a_missing_one(tmp_path, capsys) -> None:
    ran: list[tuple[list[str], Path]] = []
    front_end = make_front_end(tmp_path, built=False)
    ensure_front_end(front_end, lambda command, cwd: ran.append((list(command), cwd)) or 0)
    assert ran == [(["npm", "ci"], front_end), (["npm", "run", "build"], front_end)]
    assert "building the front end" in capsys.readouterr().out


def test_ensure_front_end_only_builds_with_installed_modules(tmp_path) -> None:
    ran: list[list[str]] = []
    front_end = make_front_end(tmp_path, built=False)
    (front_end / "node_modules").mkdir()
    ensure_front_end(front_end, lambda command, cwd: ran.append(list(command)) or 0)
    assert ran == [["npm", "run", "build"]]


def test_ensure_front_end_leaves_a_current_build_alone(tmp_path) -> None:
    ensure_front_end(make_front_end(tmp_path, built=True), lambda command, cwd: pytest.fail())


def test_ensure_front_end_goes_on_without_npm_or_after_a_failed_step(tmp_path, capsys) -> None:
    def missing(command, cwd) -> int:
        raise FileNotFoundError("npm")

    ensure_front_end(make_front_end(tmp_path / "a", built=False), missing)
    ran: list[list[str]] = []
    ensure_front_end(
        make_front_end(tmp_path / "b", built=False),
        lambda command, cwd: ran.append(list(command)) or 1,
    )
    assert ran == [["npm", "ci"]]
    output = capsys.readouterr().out
    assert "cannot build the front end" in output
    assert "npm ci exited with code 1" in output
