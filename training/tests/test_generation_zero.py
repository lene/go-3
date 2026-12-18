"""The dashboard's "create generation 0" of a training size (`generation_zero.py`), and the
launch of a size once it has one."""

import json
import shlex
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_cloud import BUCKET, LEDGER, generation_zero
from test_dashboard import (
    POST,
    BucketAws,
    Clock,
    FakeProcesses,
    fake_github,
    launch_form,
    request,
    stack,
)

from go3d_training.cloud import CloudError
from go3d_training.dashboard import Config, Dashboard, DashboardError, serve
from go3d_training.generation_zero import (
    STAGED_LAUNCHER,
    GenerationZero,
    run_streamed,
)
from go3d_training.store import checkpoint_path, generation_dir, model_path

PUBLISH_FAILURE = "software.amazon.awssdk.services.s3.model.S3Exception: Access Denied"


class FakeSteps:
    """The two steps on paper: the export writes the local model, the publish puts it in the
    fake bucket, or fails while `publish_fails`."""

    def __init__(self, aws: BucketAws, models: Path) -> None:
        self.aws = aws
        self.models = models
        self.commands: list[list[str]] = []
        self.directories: list[Path] = []
        self.environments: list[Mapping[str, str]] = []
        self.publish_fails = False

    def __call__(
        self,
        command: Sequence[str],
        cwd: Path,
        environment: Mapping[str, str],
        line: Callable[[str], None],
        limit: float,
    ) -> int:
        self.commands.append(list(command))
        self.directories.append(cwd)
        self.environments.append(environment)
        # sbt takes the program and its arguments as one argument
        words = shlex.split(" ".join(command))
        size = int(words[words.index("--size") + 1])
        if "go3d_training.export" in command:
            path = model_path(self.models, size, 0)
            path.parent.mkdir(parents=True)
            path.write_text("model")
            checkpoint_path(self.models, size, 0).write_text("checkpoint")
            line(f"wrote {path}")
            return 0
        if self.publish_fails:
            line(PUBLISH_FAILURE)
            return 1
        self.aws.objects[generation_zero(BUCKET, size)] = "model"
        line(f"uploaded {generation_zero(BUCKET, size)}")
        return 0

    def steps(self) -> list[str]:
        return ["export" if "go3d_training.export" in c else "publish" for c in self.commands]


@pytest.fixture
def aws() -> BucketAws:
    return BucketAws()


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(stack(), tmp_path / "runs", tmp_path / "models", tmp_path, tmp_path / "dist")


@pytest.fixture
def board(config, aws) -> Dashboard:
    return Dashboard(config, aws, Clock(), FakeProcesses(), github=fake_github)


@pytest.fixture
def steps(board, aws, config) -> FakeSteps:
    fake = FakeSteps(aws, config.models)
    board.generation_zero = replace(board.generation_zero, run=fake)
    return fake


@pytest.fixture
def server(board, config) -> Iterator[int]:
    running = serve(board, 0)
    thread = threading.Thread(target=running.serve_forever, daemon=True)
    thread.start()
    yield running.server_address[1]
    running.shutdown()
    running.server_close()


def only_job(board: Dashboard) -> dict[str, Any]:
    [job] = board.jobs_view()["jobs"]
    return job


def bucket_zero(board: Dashboard, size: int) -> bool | None:
    sizes = {view["size"]: view for view in board.generations.view()["sizes"]}
    return sizes[size]["generation_zero"]["bucket"]


def test_a_size_without_generation_zero_gets_it_exported_and_published(
    board, aws, config, steps
) -> None:
    assert bucket_zero(board, 11) is False
    job = board.create_generation_zero("11")
    assert (job["kind"], job["size"], job["state"]) == ("generation 0", 11, "queued")
    assert job["description"] == "create generation 0 of size 11"
    assert board.work_once(timeout=1)
    done = only_job(board)
    assert done["state"] == "done", done["error"]
    assert generation_zero(BUCKET, 11) in aws.objects
    assert model_path(config.models, 11, 0).is_file()
    export, publish = steps.commands
    models = str(config.models.resolve())
    assert export[:3] == [sys.executable, "-m", "go3d_training.export"]
    assert export[3:] == ["--size", "11", "--generation", "0", "--out", models]
    # the checkout has no staged launcher: the publish goes through sbt, in the repository
    assert publish[-1] == (
        f"engine/runMain go3d.engine.PublishModels --model-store {models} --bucket {BUCKET} "
        "--size 11"
    )
    assert steps.directories[1] == config.repository
    # the publish gets the dashboard's profile and the stack's region
    assert steps.environments[1]["AWS_REGION"] == "eu-central-1"
    # the lines of both steps show in the job list
    assert f"uploaded {generation_zero(BUCKET, 11)}" in done["lines"]
    assert any(line.startswith("wrote ") for line in done["lines"])
    # and the panel lists it at once, not after the bucket's cache has expired
    assert bucket_zero(board, 11) is True


def test_the_publish_goes_through_the_staged_launcher_if_the_checkout_has_one(
    board, config, steps
) -> None:
    launcher = config.repository / STAGED_LAUNCHER
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\n")
    board.create_generation_zero("13")
    assert board.work_once(timeout=1)
    publish = steps.commands[1]
    assert publish[:4] == [str(launcher), "-main", "go3d.engine.PublishModels", "--"]
    assert publish[4:] == [
        *("--model-store", str(config.models.resolve()), "--bucket", BUCKET, "--size", "13")
    ]


def test_a_size_with_generation_zero_in_the_bucket_is_refused(board, aws, steps) -> None:
    aws.objects[generation_zero(BUCKET, 9)] = "model"
    objects = dict(aws.objects)
    with pytest.raises(DashboardError, match="size 9 has generation 0 already"):
        board.create_generation_zero("9")
    assert board.jobs_view()["jobs"] == []
    assert steps.commands == []
    assert aws.objects == objects


@pytest.mark.parametrize("size", ["15", "3", "6", "x"])
def test_a_size_that_is_not_a_training_size_is_refused_with_the_list(board, aws, size) -> None:
    calls = len(aws.calls)
    with pytest.raises(DashboardError, match="size must"):
        board.create_generation_zero(size)
    # not even the bucket is asked
    assert aws.calls[calls:] == []
    assert board.jobs_view()["jobs"] == []


def test_the_refusal_of_a_size_names_the_list(board) -> None:
    with pytest.raises(DashboardError, match="must be one of 5, 7, 9, 11, 13"):
        board.create_generation_zero("15")


def test_a_failed_publish_keeps_the_export_and_the_next_try_only_publishes(
    board, aws, config, steps
) -> None:
    steps.publish_fails = True
    board.create_generation_zero("11")
    assert board.work_once(timeout=1)
    failed = only_job(board)
    assert failed["state"] == "failed"
    assert failed["error"].startswith("PublishModels exited with code 1")
    assert PUBLISH_FAILURE in failed["error"]
    assert PUBLISH_FAILURE in failed["lines"]
    assert model_path(config.models, 11, 0).is_file()
    assert generation_zero(BUCKET, 11) not in aws.objects
    steps.publish_fails = False
    board.create_generation_zero("11")
    assert board.work_once(timeout=1)
    again = board.jobs_view()["jobs"][0]
    assert again["state"] == "done", again["error"]
    assert steps.steps() == ["export", "publish", "publish"]
    assert "published without an export" in again["lines"][0]
    assert generation_zero(BUCKET, 11) in aws.objects


def test_a_failed_export_publishes_nothing(board, aws, config) -> None:
    def failing(command, cwd, environment, line, limit) -> int:
        line("export-generation: error: the model store is not writable")
        return 2

    board.generation_zero = replace(board.generation_zero, run=failing)
    board.create_generation_zero("13")
    assert board.work_once(timeout=1)
    failed = only_job(board)
    assert failed["state"] == "failed"
    assert failed["error"].startswith("export-generation exited with code 2")
    assert "not writable" in failed["error"]
    assert generation_zero(BUCKET, 13) not in aws.objects


def test_a_size_whose_generation_zero_is_being_created_is_refused(board, steps) -> None:
    board.create_generation_zero("11")
    with pytest.raises(DashboardError, match="queued or running already"):
        board.create_generation_zero("11")
    # another size is not held up
    board.create_generation_zero("13")
    assert [job["size"] for job in board.jobs_view()["jobs"]] == [13, 11]


def test_a_plan_of_a_size_without_generation_zero_names_the_button(board, aws) -> None:
    with pytest.raises(CloudError, match="create generation 0") as refused:
        board.plan_launch(launch_form(size=13))
    assert f"no generation 0 at {generation_zero(BUCKET, 13)}" in str(refused.value)
    assert not aws.operations("run-instances")
    assert LEDGER not in aws.objects


def test_a_size_with_its_new_generation_zero_launches_as_any_other(board, aws, steps) -> None:
    board.create_generation_zero("11")
    assert board.work_once(timeout=1)
    plan = board.plan_launch(launch_form(size=11))
    assert plan["offers"]
    assert plan["reservation"]["usd"] > 0
    board.confirm_launch(plan["plan_id"])
    assert board.work_once(timeout=1)
    launched = board.jobs_view()["jobs"][0]
    assert (launched["kind"], launched["state"]) == ("launch", "done")
    assert launched["run_id"].split("-")[1] == "11"
    assert aws.operations("run-instances")


def test_generation_zero_is_created_through_the_api(server, aws, steps) -> None:
    status, _, body = request(server, "POST", "/api/generations/11/zero", {}, POST)
    assert status == 200
    assert json.loads(body)["kind"] == "generation 0"
    status, _, body = request(server, "POST", "/api/generations/7/zero", {}, POST)
    assert (status, json.loads(body)) == (400, {"error": "size 7 has generation 0 already"})
    # as every POST, it needs the dashboard's header
    headers = {"Content-Type": "application/json"}
    status, _, _ = request(server, "POST", "/api/generations/13/zero", {}, headers)
    assert status == 403


def test_a_step_streams_its_output_lines_and_gives_its_exit_code(tmp_path) -> None:
    lines: list[str] = []
    # a Python step's lines come as it writes them, not when its buffer is full
    script = "import os, sys; print('out'); print(os.environ['ZERO'], file=sys.stderr); sys.exit(3)"
    command = [sys.executable, "-c", script]
    code = run_streamed(command, tmp_path, {"ZERO": "zero"}, lines.append, 60)
    assert (code, lines) == (3, ["out", "zero"])


def test_the_export_runs_in_the_training_directory(tmp_path) -> None:
    calls: list[Path] = []

    def record(command, cwd, environment, line, limit) -> int:
        calls.append(cwd)
        return 0

    creator = GenerationZero(
        tmp_path / "models", tmp_path, "sbt", {}, tmp_path / "training", record
    )
    creator.create(5, BUCKET, lambda text: None)
    assert calls == [tmp_path / "training", tmp_path]


SLEEPS = f"{sys.executable} -c 'import time; time.sleep(60)'"


def test_a_step_that_outlives_its_limit_is_killed_and_fails_the_job(tmp_path) -> None:
    models = tmp_path / "models"
    for path in (model_path(models, 5, 0), checkpoint_path(models, 5, 0)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("model")
    # an sbt that never ends, as one waiting for its boot lock
    creator = GenerationZero(models, tmp_path, SLEEPS, {}, tmp_path, limit_seconds=0.5)
    started = time.monotonic()
    with pytest.raises(DashboardError, match=r"PublishModels did not end within 0\.5 s"):
        creator.create(5, BUCKET, lambda text: None)
    assert time.monotonic() - started < 30


def test_a_store_path_that_sbt_cannot_pass_fails_before_any_step(tmp_path) -> None:
    calls: list[list[str]] = []

    def record(command, cwd, environment, line, limit) -> int:
        calls.append(list(command))
        return 0

    creator = GenerationZero(tmp_path / "my models", tmp_path, "sbt", {}, tmp_path, record)
    with pytest.raises(DashboardError, match="has a space"):
        creator.create(5, BUCKET, lambda text: None)
    assert calls == []


@pytest.mark.parametrize(
    ("written", "missing"),
    [([], "model.onnx and model.pt"), (["model.onnx"], "model.pt"), (["model.pt"], "model.onnx")],
)
def test_an_incomplete_local_generation_zero_is_refused(tmp_path, written, missing) -> None:
    # as an export killed midway leaves it: the export would refuse the directory for good, and a
    # model without its checkpoint is no generation that training can go on from
    models = tmp_path / "models"
    directory = generation_dir(models, 11, 0)
    directory.mkdir(parents=True)
    for name in written:
        (directory / name).write_text("x")
    calls: list[list[str]] = []

    def record(command, cwd, environment, line, limit) -> int:
        calls.append(list(command))
        return 0

    creator = GenerationZero(models, tmp_path, "sbt", {}, tmp_path, record)
    with pytest.raises(DashboardError, match=f"{directory} is an incomplete generation 0") as error:
        creator.create(11, BUCKET, lambda text: None)
    assert f"without {missing}: remove it" in str(error.value)
    assert calls == []


def test_the_export_command_writes_generation_zero(tmp_path) -> None:
    # the module the job runs, run as the job runs it: without its main guard it would exit 0
    # and write nothing
    training = Path(__file__).resolve().parents[1]
    creator = GenerationZero(tmp_path / "models", tmp_path, "sbt", {}, training)
    lines: list[str] = []
    code = run_streamed(creator.export_command(3), training, {}, lines.append, 300)
    assert code == 0, lines
    assert model_path(tmp_path / "models", 3, 0).is_file()
    assert checkpoint_path(tmp_path / "models", 3, 0).is_file()
