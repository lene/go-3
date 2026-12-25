import json
import re
import shlex
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from test_cloud import BUCKET, NOW
from test_dashboard import BucketAws, Clock

from go3d_training import evaluation, processes, series
from go3d_training.cloud import CloudError
from go3d_training.evaluation import (
    ENGINE,
    SERVER,
    STRATEGIES,
    Generations,
    StoredGeneration,
    TestMatches,
    bot_seed,
    jsonl,
    merged_matches,
    rating_results,
    server_line,
    size_view,
    training_summary,
)
from go3d_training.export import export_generation
from go3d_training.network import NetworkConfig
from go3d_training.sources import Bucket, DashboardError
from go3d_training.store import (
    generation_dir,
    match_log_path,
    metrics_path,
    model_path,
)
from go3d_training.store import test_log_path as log_of_tests

SIZE = 5


def match_line(generation: int, attempt: int, wins: int, promoted: bool, **changes: Any) -> dict:
    return {
        "size": SIZE,
        "generation": generation,
        "opponent": generation - 1,
        "attempt": attempt,
        "games": 100,
        "simulations": 200,
        "seed": attempt,
        "threshold": 55,
        "komi": 4.5,
        "candidate_wins": wins,
        "candidate_wins_as_black": wins // 2,
        "candidate_wins_as_white": wins - wins // 2,
        "promoted": promoted,
        "moved_to": f"5/{generation}" if promoted else f"5/rejected/{generation}-{attempt}",
        "duration_seconds": 3600.0,
        "finished": f"2026-12-1{generation}T0{attempt}:00:00Z",
        **changes,
    }


def a_test_line(player: int, opponent: dict, wins: int, games: int = 10, **changes: Any) -> dict:
    return {
        "size": SIZE,
        "player": player,
        "opponent": opponent,
        "games": games,
        "simulations": 200,
        "seed": 1,
        "komi": 5.5,
        "wins": wins,
        "wins_as_black": wins // 2,
        "wins_as_white": wins - wins // 2,
        "played": ENGINE,
        "game_ids": [],
        "duration_seconds": 60.0,
        "finished": "2026-12-15T10:00:00Z",
        **changes,
    }


METRICS = {
    "size": SIZE,
    "generation": 1,
    "parent": 0,
    "old_komi": 4.5,
    "new_komi": 5.5,
    "record_generations": [0],
    "records": 200,
    "samples": 21000,
    "epochs": 2,
    "losses": [
        {"epoch": 1, "policy": 4.1, "value": 0.9, "total": 5.0},
        {"epoch": 2, "policy": 3.9, "value": 0.7, "total": 4.6},
    ],
    "duration_seconds": 120.0,
}

# two promotions and a rejection: candidate 2 lost its first attempt
MATCHES = [
    match_line(1, 1, 70, True),
    match_line(2, 1, 50, False),
    match_line(2, 2, 60, True),
]


def test_a_log_line_that_is_not_an_object_is_left_out() -> None:
    assert jsonl('{"a": 1}\n[1]\nnot json\n{"b": 2}\n{"c": ') == [{"a": 1}, {"b": 2}]


def test_copies_of_a_match_log_merge_into_each_match_once() -> None:
    local = "\n".join(json.dumps(line) for line in MATCHES[:2])
    bucket = "\n".join(json.dumps(line) for line in reversed(MATCHES))
    assert merged_matches(local, bucket, "") == MATCHES


def test_each_generation_has_its_promotion_metrics_and_rating() -> None:
    local = {0: StoredGeneration(None, 4.5), 1: StoredGeneration(METRICS, 5.5)}
    bucket = {0: StoredGeneration(), 1: StoredGeneration(METRICS), 2: StoredGeneration()}
    view = size_view(SIZE, local, bucket, MATCHES, [])
    zero, one, two = view["generations"]
    assert [row["generation"] for row in view["generations"]] == [0, 1, 2]
    assert (zero["promotion"], zero["training"], zero["komi"], zero["rating"]) == (
        None,
        None,
        4.5,
        0,
    )
    assert (one["local"], one["bucket"], two["local"], two["bucket"]) == (True, True, False, True)
    assert one["training"]["final_loss"] == {"policy": 3.9, "value": 0.7, "total": 4.6}
    assert (one["training"]["records"], one["training"]["epochs"], one["komi"]) == (200, 2, 5.5)
    promotion = two["promotion"]
    assert (promotion["candidate_wins"], promotion["games"], promotion["attempt"]) == (60, 100, 2)
    assert [rejection["attempt"] for rejection in two["rejections"]] == [1]
    # generation 2 has no training.json: shown as none, not made up
    assert (two["training"], two["komi"]) == (None, None)
    assert 0 < one["rating"] < two["rating"]


def test_the_gains_are_those_of_the_kept_epoch_over_the_baselines() -> None:
    held_out = [
        {"epoch": 1, "validation_policy": 4.0, "validation_value": 0.75},
        {"epoch": 2, "validation_policy": 3.0, "validation_value": 1.5},
    ]
    metrics = {
        **METRICS,
        "best_epoch": 1,
        "uniform_policy": 4.5,
        "value_baseline": 1.0,
        "losses": held_out,
    }
    summary = training_summary(metrics)
    assert summary is not None
    assert (summary["policy_gain"], summary["value_gain"]) == (0.5, 0.25)


@pytest.mark.parametrize(
    "changes",
    [
        {},  # a training.json from before the baselines
        {"best_epoch": 1, "uniform_policy": None, "value_baseline": None},  # none held out
        {"best_epoch": 9, "uniform_policy": 4.5, "value_baseline": 1.0},  # no such epoch
        {"best_epoch": 1, "uniform_policy": 4.5, "value_baseline": 1.0, "losses": ["x"]},
        {"best_epoch": 1, "uniform_policy": 4.5, "value_baseline": 1.0},  # no held-out losses
    ],
)
def test_without_baselines_or_held_out_losses_there_are_no_gains(changes: dict[str, Any]) -> None:
    summary = training_summary({**METRICS, **changes})
    assert summary is not None
    assert (summary["policy_gain"], summary["value_gain"]) == (None, None)


def test_a_rejected_candidate_does_not_move_the_generations_ratings() -> None:
    local = {g: StoredGeneration() for g in (0, 1, 2)}
    with_rejection = size_view(SIZE, local, None, MATCHES, [])["generations"]
    without = size_view(SIZE, local, None, [MATCHES[0], MATCHES[2]], [])["generations"]
    assert [row["rating"] for row in with_rejection] == pytest.approx(
        [row["rating"] for row in without]
    )


def test_only_generation_0_is_listed_with_rating_0_and_no_matches() -> None:
    view = size_view(SIZE, {0: StoredGeneration()}, None, [], [])
    [row] = view["generations"]
    assert (row["generation"], row["rating"], row["promotion"], row["rejections"]) == (
        0,
        0,
        None,
        [],
    )
    assert row["bucket"] is None
    assert view["bots"] == view["tests"] == []


def test_a_test_match_shows_on_its_row_moves_the_rating_and_rates_the_bot() -> None:
    local = {g: StoredGeneration() for g in (0, 1, 2)}
    before = size_view(SIZE, local, None, MATCHES, [])["generations"][2]["rating"]
    tests = [
        a_test_line(2, {"strategy": "closestToCenter"}, 7),
        a_test_line(2, {"generation": 0}, 9),
    ]
    view = size_view(SIZE, local, None, MATCHES, tests)
    row = view["generations"][2]
    assert [line["wins"] for line in row["tests"]] == [7, 9]
    assert row["rating"] != before
    [bot] = view["bots"]
    assert (bot["strategy"], bot["games"]) == ("closestToCenter", 10)
    assert bot["rating"] < row["rating"]


def test_a_test_match_of_a_rejected_candidate_is_not_one_of_the_generation() -> None:
    local = {g: StoredGeneration() for g in (0, 1, 2)}
    line = a_test_line(2, {"generation": 0}, 1, attempt=1)
    bots = a_test_line(2, {"strategy": series.BOTS[0]}, 1, attempt=1)
    view = size_view(SIZE, local, None, MATCHES, [line, bots])
    row = view["generations"][2]
    assert (row["tests"], row["bot_win_rate"]) == ([], None)
    assert series.missing([bots], 2) == list(series.BOTS)
    assert [each.player for each in rating_results([], [line])] == ["candidate 2-1"]


def test_a_row_has_the_win_rate_against_the_bots_and_the_size_offers_the_series() -> None:
    local = {g: StoredGeneration() for g in (0, 1, 2)}
    tests = [
        a_test_line(1, {"strategy": "closestToCenter"}, 7),
        a_test_line(1, {"generation": 0}, 10),
    ]
    view = size_view(SIZE, local, None, MATCHES, tests)
    assert [row["bot_win_rate"] for row in view["generations"]] == [None, 0.7, None]
    assert view["series"]["offer"] == 2
    assert view["series"]["bots"] == list(series.BOTS)


def test_a_generation_without_a_match_has_no_rating() -> None:
    view = size_view(SIZE, {0: StoredGeneration(), 3: StoredGeneration()}, None, [], [])
    assert [row["rating"] for row in view["generations"]] == [0, None]


# the stores


@pytest.fixture
def models(tmp_path: Path) -> Path:
    return tmp_path / "models"


def real_model(models: Path, generation: int, size: int = SIZE) -> None:
    """A real generation, whose model has a komi in its metadata, as a copy of generation 0."""
    path = model_path(models, size, 0)
    if not path.is_file():
        export_generation(models, NetworkConfig(size, blocks=1, channels=4), 0, seed=0)
    if generation != 0:
        generation_dir(models, size, generation).mkdir(parents=True)
        model_path(models, size, generation).write_bytes(path.read_bytes())


def fake_model(models: Path, generation: int, size: int = SIZE) -> None:
    generation_dir(models, size, generation).mkdir(parents=True, exist_ok=True)
    model_path(models, size, generation).write_text("model")


def write_lines(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


def bucket_of(aws: BucketAws) -> Bucket:
    return Bucket(aws, BUCKET, "eu-central-1", Clock())


def test_the_local_store_and_the_bucket_give_the_generations(models: Path) -> None:
    real_model(models, 0)
    fake_model(models, 1)
    metrics_path(models, SIZE, 1).write_text(json.dumps(METRICS))
    write_lines(match_log_path(models, SIZE), MATCHES[:1])
    aws = BucketAws()
    aws.objects[f"s3://{BUCKET}/5/2/model.onnx"] = "model"
    aws.objects[f"s3://{BUCKET}/5/2/training.json"] = json.dumps({**METRICS, "generation": 2})
    state = f"s3://{BUCKET}/training/state/5/models/matches.jsonl"
    aws.objects[state] = "".join(json.dumps(line) + "\n" for line in MATCHES)
    view = Generations(models, lambda: bucket_of(aws)).view()
    assert view["bucket_error"] is None
    sizes = {size["size"]: size for size in view["sizes"]}
    zero, one, two = sizes[5]["generations"]
    # the komi of generation 0 is that of its model, the metrics of 1 are local, of 2 the bucket's
    assert (zero["komi"], zero["local"], zero["bucket"]) == (4.5, True, False)
    assert (one["komi"], one["training"]["records"]) == (5.5, 200)
    assert (two["local"], two["bucket"], two["training"]["new_komi"]) == (False, True, 5.5)
    assert two["promotion"]["attempt"] == 2
    # the bucket of the fake AWS has generation 0 of size 7
    assert [row["generation"] for row in sizes[7]["generations"]] == [0]


def test_the_bot_series_of_a_host_in_the_cloud_state_shows_with_the_local_tests(
    models: Path,
) -> None:
    fake_model(models, 0)
    local = a_test_line(0, {"strategy": "random"}, 5)
    write_lines(log_of_tests(models, SIZE), [local])
    aws = BucketAws()
    aws.objects[f"s3://{BUCKET}/5/1/model.onnx"] = "model"
    hosts = [a_test_line(1, {"strategy": bot}, 9) for bot in series.BOTS]
    state = f"s3://{BUCKET}/training/state/5/models/tests.jsonl"
    # a line in both logs counts once
    aws.objects[state] = "".join(json.dumps(line) + "\n" for line in [local, *hosts])
    size = Generations(models, lambda: bucket_of(aws)).view()["sizes"][0]
    assert [row["bot_win_rate"] for row in size["generations"]] == [0.5, 0.9]
    assert len(size["tests"]) == 1 + len(series.BOTS)


def test_every_training_size_is_listed_with_where_its_generation_zero_is(models: Path) -> None:
    fake_model(models, 0, size=11)
    sizes = {
        size["size"]: size
        for size in Generations(models, lambda: bucket_of(BucketAws())).view()["sizes"]
    }
    assert list(sizes) == [5, 7, 9, 11, 13]
    # the fake AWS's bucket has generation 0 of size 7 only
    assert sizes[7]["generation_zero"] == {"local": False, "bucket": True}
    assert sizes[11]["generation_zero"] == {"local": True, "bucket": False}
    assert sizes[13]["generation_zero"] == {"local": False, "bucket": False}
    # a size without any generation has an empty panel, no error
    assert (sizes[13]["generations"], sizes[13]["bots"], sizes[13]["tests"]) == ([], [], [])


def test_the_state_test_log_is_read_from_the_bucket_and_empty_without_it(models: Path) -> None:
    aws = BucketAws()
    aws.objects[f"s3://{BUCKET}/training/state/5/models/tests.jsonl"] = "a line\n"
    assert Generations(models, lambda: bucket_of(aws)).state_tests(5) == "a line\n"
    assert Generations(models, lambda: bucket_of(aws)).state_tests(7) == ""

    def unreadable() -> Bucket:
        raise CloudError("no credentials")

    assert Generations(models, unreadable).state_tests(5) == ""


def test_without_the_bucket_it_is_not_known_whether_it_has_generation_zero(models: Path) -> None:
    def unreadable() -> Bucket:
        raise CloudError("no credentials")

    view = Generations(models, unreadable).view()
    assert view["bucket_error"] == "no credentials"
    assert {size["generation_zero"]["bucket"] for size in view["sizes"]} == {None}


def test_the_bucket_is_listed_once_per_prefix_not_per_generation(models: Path) -> None:
    # every AWS CLI call takes about a second: a listing per generation made the panel take
    # 15 to 40 s on the real bucket
    aws = BucketAws()
    for generation in range(1, 6):
        aws.objects[f"s3://{BUCKET}/5/{generation}/model.onnx"] = "model"
        aws.objects[f"s3://{BUCKET}/5/{generation}/training.json"] = json.dumps(METRICS)
    Generations(models, lambda: bucket_of(aws)).view()
    prefixes = [call[call.index("--prefix") + 1] for call in aws.calls if "--prefix" in call]
    assert sorted(prefixes) == sorted(set(prefixes))
    assert not [prefix for prefix in prefixes if prefix[0].isdigit() and prefix.count("/") > 1]


def test_a_bucket_listing_that_fails_leaves_the_local_generations_to_show(models: Path) -> None:
    fake_model(models, 0)

    class FailingListing(BucketAws):
        def list_objects_v2(self, region: str, args: list[str]) -> Any:
            if args[args.index("--prefix") + 1] == "5/":
                raise CloudError("listing 5/ failed")
            return super().list_objects_v2(region, args)

    view = Generations(models, lambda: bucket_of(FailingListing())).view()
    assert view["bucket_error"] == "listing 5/ failed"
    sizes = {size["size"]: size for size in view["sizes"]}
    [row] = sizes[5]["generations"]
    assert (row["generation"], row["local"], row["bucket"]) == (0, True, None)
    # the other sizes' listings work
    assert [row["bucket"] for row in sizes[7]["generations"]] == [True]


def test_a_bucket_that_cannot_be_read_leaves_the_local_store_to_show(models: Path) -> None:
    fake_model(models, 0)

    def failing() -> Bucket:
        raise CloudError("no credentials")

    view = Generations(models, failing).view()
    assert view["bucket_error"] == "no credentials"
    [row] = view["sizes"][0]["generations"]
    # a model that onnx cannot read has no komi
    assert (row["generation"], row["bucket"], row["komi"]) == (0, None, None)


# test matches


@pytest.fixture
def runs(tmp_path: Path) -> Path:
    return tmp_path / "runs"


def matches_of(models: Path, runs: Path, **settings: Any) -> TestMatches:
    return TestMatches(models, runs, runs.parent, clock=Clock(), **settings)


def form(**changes: Any) -> dict:
    return {
        "size": SIZE,
        "generation": 1,
        "opponent": {"strategy": "closestToCenter"},
        "games": 10,
        "simulations": 200,
        "played": ENGINE,
        **changes,
    }


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"opponent": {"generation": 1}}, "cannot play itself"),
        ({"opponent": {"generation": 3}}, "generation 3 of size 5 is not in the local store"),
        ({"generation": 4}, "generation 4 of size 5 is not in the local store"),
        ({"opponent": {"strategy": "closestToCenter,cheat"}}, "no strategy 'cheat'"),
        ({"opponent": "closestToCenter"}, "the opponent"),
        ({"games": 9}, "even"),
        ({"games": 12, "played": SERVER}, "from 2 to 10"),
        ({"simulations": 0}, "simulations"),
        ({"size": 11}, "size"),
        ({"played": "cloud"}, "engine"),
        ({"seed": -1}, "seed"),
    ],
)
def test_a_test_match_the_store_does_not_allow_is_refused(models, runs, changes, problem) -> None:
    fake_model(models, 0)
    fake_model(models, 1)
    matches, refused = matches_of(models, runs), form(**changes)
    with pytest.raises(DashboardError, match=problem):
        matches.start(refused)


def test_the_series_queues_a_test_match_per_bot_of_the_offered_generation_once(
    models, runs
) -> None:
    fake_model(models, 0)
    fake_model(models, 1)
    matches = matches_of(models, runs)
    queued = matches.start_series(SIZE)
    assert queued["generation"] == 1
    requests = [job["request"] for job in queued["jobs"]]
    assert [r["opponent"]["strategy"] for r in requests] == list(series.BOTS)
    assert {(r["games"], r["simulations"], r["played"]) for r in requests} == {
        (series.GAMES, series.SIMULATIONS, ENGINE)
    }
    # started again while they are under way, it queues none
    assert matches.start_series(SIZE)["jobs"] == []


def test_the_series_leaves_out_the_bots_that_a_host_played(models, runs) -> None:
    fake_model(models, 0)
    fake_model(models, 1)
    played = json.dumps(a_test_line(1, {"strategy": series.BOTS[0]}, 9)) + "\n"
    states = {SIZE: played}
    matches = matches_of(models, runs, state_tests=lambda size: states.get(size, ""))
    requests = [job["request"] for job in matches.start_series(SIZE)["jobs"]]
    assert [r["opponent"]["strategy"] for r in requests] == list(series.BOTS[1:])


def test_the_series_is_refused_where_none_is_offered(models, runs) -> None:
    fake_model(models, 0)
    with pytest.raises(DashboardError, match="no bot series is offered for size 5"):
        matches_of(models, runs).start_series(SIZE)


def test_a_test_match_without_a_seed_gets_one(models, runs) -> None:
    fake_model(models, 1)
    request = matches_of(models, runs).request(form())
    assert request.seed == int(NOW.timestamp())
    assert matches_of(models, runs).request(form(seed=3)).seed == 3


# a fake sbt that plays `go3d.engine.Versus`: it appends a test log line as the JVM does
FAKE_SBT = r"""
import json, os, sys, time
args = sys.argv[-1].split()
assert args[0] == "engine/runMain" and args[1] == "go3d.engine.Versus", args
options = dict(zip(args[2::2], args[3::2]))
mode = os.environ.get("FAKE_VERSUS", "win")
print("1 of 10 games played", flush=True)
if mode == "fail":
    print("generation 1 does not load", file=sys.stderr)
    sys.exit(1)
if mode == "stubborn":
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode in ("sleep", "stubborn"):
    time.sleep(60)
opponent = options["--opponent"]
line = {
    "size": int(options["--size"]), "player": int(options["--generation"]),
    "opponent": {"generation": int(opponent)} if opponent.isdigit() else {"strategy": opponent},
    "games": int(options["--games"]), "simulations": int(options["--simulations"]),
    "seed": int(options["--seed"]), "komi": 5.5, "wins": 7, "wins_as_black": 4,
    "wins_as_white": 3, "played": "engine", "game_ids": [], "duration_seconds": 1.0,
    "finished": "2026-12-15T10:00:00Z",
}
log = os.path.join(options["--model-store"], options["--size"], "tests.jsonl")
with open(log, "a") as out:
    out.write(json.dumps(line) + "\n")
print("player won 7 of 10 games: 4 of 5 as Black, 3 of 5 as White", flush=True)
"""


@pytest.fixture
def fake_sbt(tmp_path: Path) -> str:
    script = tmp_path / "fake_sbt.py"
    script.write_text(FAKE_SBT)
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"


def run_one(matches: TestMatches, **changes: Any) -> dict:
    job = matches.start(form(**changes))
    assert matches.work_once(timeout=0)
    return next(j for j in matches.view()["jobs"] if j["job_id"] == job["job_id"])


def test_an_engine_test_match_logs_its_line_and_shows_it(models, runs, fake_sbt) -> None:
    fake_model(models, 0)
    fake_model(models, 1)
    write_lines(match_log_path(models, SIZE), MATCHES[:1])
    matches = matches_of(models, runs, sbt=fake_sbt, device="cpu", parallel=32)
    job = run_one(matches, seed=5)
    assert job["state"] == "done", job
    assert job["kind"] == "test"
    assert job["result"]["wins"] == 7
    assert "player won 7 of 10 games: 4 of 5 as Black, 3 of 5 as White" in job["lines"]
    [line] = jsonl(log_of_tests(models, SIZE).read_text())
    assert line == job["result"]
    assert match_log_path(models, SIZE).read_text() == json.dumps(MATCHES[0]) + "\n"
    row = Generations(models, lambda: bucket_of(BucketAws())).view()["sizes"][0]["generations"][1]
    assert [test["wins"] for test in row["tests"]] == [7]
    assert row["rating"] is not None


def test_the_engine_gets_the_options_of_versus(models, runs) -> None:
    matches = matches_of(models, runs, device="cpu", parallel=32)
    fake_model(models, 1)
    fake_model(models, 0)
    request = matches.request(form(opponent={"generation": 0}, seed=5))
    store = str(models.resolve())
    assert matches.engine_args(request) == [
        *("--size", "5", "--generation", "1", "--opponent", "0", "--games", "10"),
        *("--simulations", "200", "--seed", "5", "--parallel", "10"),
        *("--model-store", store, "--device", "cpu"),
    ]


def test_an_engine_that_fails_fails_the_job_with_its_last_lines(
    models, runs, fake_sbt, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_VERSUS", "fail")
    fake_model(models, 1)
    job = run_one(matches_of(models, runs, sbt=fake_sbt))
    assert job["state"] == "failed"
    assert "exited with code 1" in job["error"]
    assert "generation 1 does not load" in job["error"]
    assert not log_of_tests(models, SIZE).exists()


def wait_until(condition, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def test_a_stopped_test_match_ends_its_processes_and_logs_nothing(
    models, runs, fake_sbt, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_VERSUS", "sleep")
    fake_model(models, 1)
    matches = matches_of(models, runs, sbt=fake_sbt)
    job = matches.start(form())
    worker = threading.Thread(target=matches.work_once, kwargs={"timeout": 0})
    worker.start()
    running = matches.jobs[0]
    log = running.log
    assert log is not None
    wait_until(lambda: log.is_file() and "games played" in log.read_text())
    matches.stop(job["job_id"])
    worker.join(30)
    assert running.state == "stopped"
    assert all(process.poll() is not None for process in running.processes)
    assert not log_of_tests(models, SIZE).exists()
    with pytest.raises(DashboardError, match="has ended"):
        matches.stop(job["job_id"])


def test_a_queued_test_match_that_is_stopped_never_plays(models, runs, fake_sbt) -> None:
    fake_model(models, 1)
    matches = matches_of(models, runs, sbt=fake_sbt)
    job = matches.start(form())
    assert matches.stop(job["job_id"])["state"] == "stopped"
    assert not matches.work_once(timeout=0)
    with pytest.raises(DashboardError, match="no test match"):
        matches.stop("unknown")


# a fake JVM: GoServer serves games that Black wins once its bot has played; BotClient plays
FAKE_JVM = r"""
import http.server, json, os, sys, time, urllib.request
main, args = sys.argv[1], sys.argv[2:]
options = dict(zip(args[::2], args[1::2]))
with open(os.environ["FAKE_JVM_CALLS"], "a") as calls:
    calls.write(json.dumps([main, *args]) + "\n")
def event(**fields):
    with open(os.environ["FAKE_JVM_EVENTS"], "a") as events:
        events.write(json.dumps({**fields, "time": time.time()}) + "\n")
if main == "go3d.server.GoServer":
    if os.environ.get("FAKE_SERVER") == "fail":
        print("address in use", flush=True)
        sys.exit(1)
    games = {}
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parts = self.path.split("?")[0].strip("/").split("/")
            if parts[0] == "health":
                body = 1
            elif parts[0] == "new":
                event(new=self.path)
                game_id = f"G{len(games):05d}"
                games[game_id] = {"over": False, "komi": self.path.split("komi=")[1]}
                body = {"id": game_id, "size": int(parts[1])}
            elif parts[0] == "play":
                games[parts[1]] = {"over": True, "winner": {"color": "@"}}
                body = 1
            else:
                body = games[parts[1]]
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def log_message(self, *args):
            pass
    print("server started", flush=True)
    http.server.HTTPServer(("127.0.0.1", int(options["--port"])), Handler).serve_forever()
else:
    if options["--color"] == "b":
        url = f"http://127.0.0.1:{options['--port']}/play/{options['--game-id']}"
        urllib.request.urlopen(url).read()
    event(ended=options["--game-id"])
    print(f"game over: {options['--game-id']}", flush=True)
"""


@pytest.fixture
def fake_jvm(tmp_path: Path, monkeypatch) -> tuple[list[str], Path]:
    script = tmp_path / "fake_jvm.py"
    script.write_text(FAKE_JVM)
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_JVM_CALLS", str(calls))
    monkeypatch.setenv("FAKE_JVM_EVENTS", str(tmp_path / "events.jsonl"))
    return [sys.executable, str(script)], calls


def events_of(calls: Path) -> list[dict]:
    """What the fake server and bots logged: each game's creation and each bot's end."""
    return jsonl((calls.parent / "events.jsonl").read_text())


def by_game_and_colour(bots: list[list[str]]) -> dict[tuple[str, str], list[str]]:
    """The command lines of the bots, by game and colour: the two of a game start together."""
    found = {(bot[bot.index("--game-id") + 1], bot[bot.index("--color") + 1]): bot for bot in bots}
    return dict(sorted(found.items()))


def test_a_server_test_match_lists_its_games_and_logs_its_line(models, runs, fake_jvm) -> None:
    jvm, calls = fake_jvm
    real_model(models, 0)
    real_model(models, 1)
    matches = matches_of(models, runs, jvm=jvm)
    job = run_one(matches, games=2, played=SERVER, simulations=8, seed=4)
    assert job["state"] == "done", job
    ids = [game["game_id"] for game in job["games"]]
    assert ids == ["G00000", "G00001"]
    # Black wins every game: the generation in the first, the bot in the second
    assert [game["player_won"] for game in job["games"]] == [True, False]
    assert job["games"][0]["replay"] == (
        'sbt "runMain go3d.client.GDXClient --server localhost --port 6030 --game-id G00000'
        ' --replay"'
    )
    assert matches.view()["replay_server"] == (
        'sbt "runMain go3d.server.GoServer --save-dir runs/test-games"'
    )
    [line] = jsonl(log_of_tests(models, SIZE).read_text())
    assert line == job["result"]
    assert (line["played"], line["game_ids"], line["wins"], line["komi"]) == (SERVER, ids, 1, 4.5)
    assert (line["wins_as_black"], line["wins_as_white"]) == (1, 0)
    assert set(line) == set(a_test_line(1, {}, 0))
    started = [json.loads(text) for text in calls.read_text().splitlines()]
    server = started[0]
    assert server[0] == "go3d.server.GoServer"
    assert server[server.index("--save-dir") + 1] == str(runs / "test-games")
    # the server is for this machine only
    assert server[server.index("--host") + 1] == "127.0.0.1"
    # every game is created at the player's komi
    news = [event["new"] for event in events_of(calls) if "new" in event]
    assert news == ["/new/5?komi=4.5", "/new/5?komi=4.5"]
    bots = by_game_and_colour(started[1:])
    assert list(bots) == [("G00000", "b"), ("G00000", "w"), ("G00001", "b"), ("G00001", "w")]
    strategies = [bot[bot.index("--strategy") + 1] for bot in bots.values()]
    assert strategies == ["model:1", "closestToCenter", "closestToCenter", "model:1"]
    model_bot = bots["G00000", "b"]
    assert model_bot[model_bot.index("--simulations") + 1] == "8"
    assert model_bot[model_bot.index("--model-store") + 1] == str(models.resolve())
    assert model_bot[model_bot.index("--seed") + 1] == str(bot_seed(4, 0, "b"))
    # the server is stopped once the games are played
    assert all(process.poll() is not None for process in matches.jobs[0].processes)


def test_a_server_test_match_between_generations_plays_both_models(models, runs, fake_jvm) -> None:
    jvm, calls = fake_jvm
    real_model(models, 0)
    real_model(models, 1)
    job = run_one(
        matches_of(models, runs, jvm=jvm), games=2, played=SERVER, opponent={"generation": 0}
    )
    assert job["state"] == "done", job
    bots = by_game_and_colour([json.loads(text) for text in calls.read_text().splitlines()][1:])
    strategies = [bot[bot.index("--strategy") + 1] for bot in bots.values()]
    assert strategies == ["model:1", "model:0", "model:0", "model:1"]


def test_a_server_that_fails_to_start_fails_the_job(models, runs, fake_jvm, monkeypatch) -> None:
    jvm, _ = fake_jvm
    monkeypatch.setenv("FAKE_SERVER", "fail")
    real_model(models, 1)
    matches = matches_of(models, runs, jvm=jvm)
    job = run_one(matches, games=2, played=SERVER)
    assert job["state"] == "failed"
    assert "the server exited with code 1" in job["error"]
    assert "address in use" in job["error"]
    assert job["games"] == []
    assert all(process.poll() is not None for process in matches.jobs[0].processes)
    assert not log_of_tests(models, SIZE).exists()


def test_games_are_spaced_out_within_the_servers_rate_limit(
    models, runs, fake_jvm, monkeypatch
) -> None:
    jvm, calls = fake_jvm
    monkeypatch.setattr(evaluation, "GAMES_PER_MINUTE", 1)
    monkeypatch.setattr(evaluation, "RATE_WINDOW_SECONDS", 1.0)
    real_model(models, 1)
    job = run_one(matches_of(models, runs, jvm=jvm), games=2, played=SERVER)
    assert job["state"] == "done", job
    # a game's bots register after its creation: the next game waits from its bots' end
    events = events_of(calls)
    news = [event["time"] for event in events if "new" in event]
    first_ended = max(event["time"] for event in events if event.get("ended") == "G00000")
    assert news[1] - first_ended >= 1.0


def test_the_server_line_counts_the_players_wins_by_colour() -> None:
    request = evaluation.TestMatchRequest(SIZE, 2, {"strategy": "random"}, 4, 8, 1, SERVER)
    games = [
        {"game_id": "A", "player_is_black": True, "player_won": True},
        {"game_id": "B", "player_is_black": False, "player_won": True},
        {"game_id": "C", "player_is_black": True, "player_won": False},
        {"game_id": "D", "player_is_black": False, "player_won": True},
    ]
    line = server_line(request, 5.5, games, 12.0, NOW)
    assert (line["wins"], line["wins_as_black"], line["wins_as_white"]) == (3, 1, 2)
    assert (line["game_ids"], line["finished"]) == (["A", "B", "C", "D"], "2026-12-09T12:00:00Z")


def test_bot_seeds_differ_per_game_and_colour() -> None:
    seeds = {bot_seed(1, number, color) for number in range(10) for color in "bw"}
    assert len(seeds) == 20
    assert all(0 <= seed < 2**63 for seed in seeds)
    # the same in every process: a digest, not Python's salted hash
    assert bot_seed(1, 0, "b") == 9115001382570100312


def test_stopping_all_stops_every_test_match(models, runs, fake_sbt) -> None:
    fake_model(models, 1)
    matches = matches_of(models, runs, sbt=fake_sbt)
    matches.start(form())
    matches.start(form())
    matches.stop_all()
    assert [job.state for job in matches.jobs] == ["stopped", "stopped"]


def test_stopping_all_kills_a_process_that_ignores_term(
    models, runs, fake_sbt, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_VERSUS", "stubborn")
    monkeypatch.setattr(processes, "STOP_SECONDS", 1)
    fake_model(models, 1)
    matches = matches_of(models, runs, sbt=fake_sbt)
    matches.start(form())
    # a daemon, as in the dashboard: stop_all must not wait for it
    threading.Thread(target=matches.work_once, kwargs={"timeout": 0}, daemon=True).start()
    running = matches.jobs[0]
    log = running.log
    assert log is not None
    wait_until(lambda: log.is_file() and "games played" in log.read_text())
    matches.stop_all()
    assert running.processes
    assert all(process.poll() is not None for process in running.processes)
    assert not log_of_tests(models, SIZE).exists()


SET_STRATEGY = Path(__file__).resolve().parents[2] / "src/main/scala/go3d/client/SetStrategy.scala"


def test_the_strategies_are_those_that_set_strategy_knows() -> None:
    source = SET_STRATEGY.read_text(encoding="utf-8")
    names = re.search(r"val Names: Seq\[String\] = Seq\(([^)]*)\)", source)
    assert names is not None
    assert tuple(re.findall(r'"(\w+)"', names.group(1))) == STRATEGIES
