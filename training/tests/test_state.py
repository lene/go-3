import fnmatch
import json
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from go3d_training.state import (
    PUSH_SECONDS,
    StateError,
    StateSync,
    aws_command,
    latest_match_log,
    published_generations,
)

BUCKET = "go3d-models"
STATE = f"s3://{BUCKET}/training/state/5"
QUIET = "--only-show-errors"
HIDDEN = ["--exclude", ".*", "--exclude", "*/.*"]


def _included(path: str, filters: list[tuple[str, str]]) -> bool:
    """Whether the AWS CLI's filters, the later winning, take the relative `path`."""
    included = True
    for kind, pattern in filters:
        if fnmatch.fnmatchcase(path, pattern):
            included = kind == "--include"
    return included


class FakeS3:
    """The AWS CLI's `s3 sync` and `s3api list-objects-v2` on a bucket of text objects, with
    the CLI's filters; a call whose arguments contain one of `failing` fails."""

    def __init__(self) -> None:
        self.objects: dict[str, str] = {}
        self.calls: list[list[str]] = []
        self.timeouts: list[float | None] = []
        self.failing: set[str] = set()

    def __call__(self, args: Sequence[str], timeout: float | None = None) -> str:
        args = list(args)
        self.calls.append(args)
        self.timeouts.append(timeout)
        if any(failing in " ".join(args) for failing in self.failing):
            raise StateError(f"aws {' '.join(args[:2])}: AccessDenied")
        if args[:2] == ["s3api", "list-objects-v2"]:
            return self._list(args)
        assert args[:2] == ["s3", "sync"]
        return self._sync(args[2:])

    def _list(self, args: list[str]) -> str:
        bucket, prefix = (args[args.index(option) + 1] for option in ("--bucket", "--prefix"))
        assert args[args.index("--delimiter") + 1] == "/"
        root = f"s3://{bucket}/{prefix}"
        rests = [uri[len(root) :] for uri in self.objects if uri.startswith(root)]
        prefixes = sorted({f"{prefix}{rest.split('/', 1)[0]}/" for rest in rests if "/" in rest})
        # a listing without a prefix may have no output at all
        if not prefixes:
            return ""
        return json.dumps({"CommonPrefixes": [{"Prefix": p} for p in prefixes]})

    def _sync(self, args: list[str]) -> str:
        *options, source, target = args
        delete = "--delete" in options
        filters = [
            (option, options[index + 1])
            for index, option in enumerate(options)
            if option in ("--include", "--exclude")
        ]
        found = self._tree(source)
        kept = {path: text for path, text in found.items() if _included(path, filters)}
        existing = self._tree(target)
        for path, text in kept.items():
            self._put(target, path, text)
        if delete:
            for path in existing:
                if path not in kept and _included(path, filters):
                    self._remove(target, path)
        return ""

    def _tree(self, root: str) -> dict[str, str]:
        if root.startswith("s3://"):
            return {
                uri[len(root) :]: text for uri, text in self.objects.items() if uri.startswith(root)
            }
        directory = Path(root)
        if not directory.is_dir():
            return {}
        return {
            str(path.relative_to(directory)): path.read_text()
            for path in directory.rglob("*")
            if path.is_file()
        }

    def _put(self, root: str, path: str, text: str) -> None:
        if root.startswith("s3://"):
            self.objects[root + path] = text
        else:
            target = Path(root) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)

    def _remove(self, root: str, path: str) -> None:
        if root.startswith("s3://"):
            del self.objects[root + path]
        else:
            (Path(root) / path).unlink()

    def syncs(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["s3", "sync"]]


def tree(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): path.read_text()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


@pytest.fixture
def s3() -> FakeS3:
    return FakeS3()


def state_sync(s3: FakeS3, tmp_path: Path) -> StateSync:
    return StateSync(s3, BUCKET, 5, tmp_path / "models", tmp_path / "selfplay")


def cloud_run_left(s3: FakeS3) -> None:
    """What a cloud run of size 5 left: generation 1 published, candidate 2 in its match, its
    records and the match log, one line longer in the state than the published one."""
    published = '{"generation": 1, "promoted": true}\n'
    s3.objects.update(
        {
            f"s3://{BUCKET}/5/0/model.onnx": "g0",
            f"s3://{BUCKET}/5/1/model.onnx": "g1",
            f"s3://{BUCKET}/5/matches.jsonl": published,
            f"s3://{BUCKET}/5/tests/run.jsonl": "a test series",
            f"{STATE}/selfplay/1/000000.json": "{}",
            f"{STATE}/selfplay/1/000001.json": "{}",
            f"{STATE}/models/candidates/2/model.onnx": "c2",
            f"{STATE}/models/candidates/2/match-progress.jsonl": "{}\n",
            f"{STATE}/models/rejected/2-1/model.onnx": "r2",
            f"{STATE}/models/matches.jsonl": published + '{"generation": 2, "promoted": false}\n',
        }
    )


def test_a_local_run_after_a_cloud_run_resumes_its_records_and_generations(s3, tmp_path) -> None:
    cloud_run_left(s3)
    said: list[str] = []
    state_sync(s3, tmp_path).pull(said.append)
    assert tree(tmp_path / "models" / "5") == {
        "0/model.onnx": "g0",
        "1/model.onnx": "g1",
        "candidates/2/match-progress.jsonl": "{}\n",
        "candidates/2/model.onnx": "c2",
        "matches.jsonl": s3.objects[f"{STATE}/models/matches.jsonl"],
        "rejected/2-1/model.onnx": "r2",
    }
    assert tree(tmp_path / "selfplay" / "5") == {"1/000000.json": "{}", "1/000001.json": "{}"}
    assert said == ["state: 2 self-play records, 1 interrupted matches"]


def test_the_pull_keeps_this_machines_test_log_and_the_push_leaves_the_hosts(s3, tmp_path) -> None:
    cloud_run_left(s3)
    s3.objects[f"{STATE}/models/tests.jsonl"] = "the host's bot series\n"
    local = tmp_path / "models" / "5" / "tests.jsonl"
    local.parent.mkdir(parents=True)
    local.write_text("this machine's test matches\n")
    sync = state_sync(s3, tmp_path)
    sync.pull(lambda line: None)
    sync.push(lambda line: None)
    assert local.read_text() == "this machine's test matches\n"
    assert s3.objects[f"{STATE}/models/tests.jsonl"] == "the host's bot series\n"


def test_a_new_size_finds_no_state_runs_and_pushes(s3, tmp_path) -> None:
    sync = state_sync(s3, tmp_path)
    sync.pull(lambda line: None)
    assert tree(tmp_path) == {}
    store, records = tmp_path / "models" / "5", tmp_path / "selfplay" / "5"
    (store / "0").mkdir()
    (store / "0" / "model.onnx").write_text("g0")
    (records / "0").mkdir()
    (records / "0" / "000000.json").write_text("{}")
    sync.push(lambda line: None)
    assert s3.objects == {
        f"{STATE}/models/0/model.onnx": "g0",
        f"{STATE}/selfplay/0/000000.json": "{}",
    }


def test_the_push_mirrors_the_unpublished_store_and_the_records(s3, tmp_path) -> None:
    cloud_run_left(s3)
    sync = state_sync(s3, tmp_path)
    sync.pull(lambda line: None)
    store, records = tmp_path / "models" / "5", tmp_path / "selfplay" / "5"
    # the match of candidate 2 promoted it, and self-play of 2 is writing a record
    (store / "candidates" / "2").rename(store / "2")
    (records / "2").mkdir()
    (records / "2" / ".000000.json.tmp").write_text("partial")
    (store / ".staging").mkdir()
    (store / ".staging" / "model.onnx").write_text("partial")
    sync.push(lambda line: None)
    state = {uri[len(STATE) + 1 :] for uri in s3.objects if uri.startswith(STATE)}
    assert state == {
        "models/2/model.onnx",
        "models/2/match-progress.jsonl",
        "models/rejected/2-1/model.onnx",
        "models/matches.jsonl",
        "selfplay/1/000000.json",
        "selfplay/1/000001.json",
    }
    # the published generations stay where they are
    assert f"s3://{BUCKET}/5/1/model.onnx" in s3.objects
    store_push, records_push = s3.syncs()[-2:]
    parts = ["--include", "[0-9]*/*", "--include", "candidates/*", "--include", "rejected/*"]
    published = ["--exclude", "0/*", "--exclude", "1/*"]
    assert store_push == [
        *("s3", "sync", QUIET, "--delete", "--exclude", "*", *parts),
        *("--include", "matches.jsonl", *published, *HIDDEN),
        *(f"{store}/", f"{STATE}/models/"),
    ]
    assert records_push == [
        "s3",
        "sync",
        QUIET,
        "--delete",
        *HIDDEN,
        f"{records}/",
        f"{STATE}/selfplay/",
    ]


def test_no_push_before_a_pull(s3, tmp_path) -> None:
    cloud_run_left(s3)
    before = dict(s3.objects)
    state_sync(s3, tmp_path).push(lambda line: None)
    assert s3.objects == before
    assert s3.calls == []


def test_a_failed_push_is_reported_and_the_next_catches_up(s3, tmp_path) -> None:
    sync = state_sync(s3, tmp_path)
    sync.pull(lambda line: None)
    (tmp_path / "selfplay" / "5" / "000000.json").write_text("{}")
    s3.failing.add("selfplay/")
    said: list[str] = []
    sync.push(said.append)
    assert said == [f"the push to {STATE}/selfplay/ failed: aws s3 sync: AccessDenied"]
    s3.failing.clear()
    sync.push(said.append)
    assert f"{STATE}/selfplay/000000.json" in s3.objects


@pytest.mark.parametrize(
    ("local", "published", "state"),
    [("a\nb\n", "a\nc\n", None), (None, "a\nb\n", "a\nc\nd\n"), ("a\nx\n", None, "a\nb\n")],
)
def test_match_logs_that_diverge_fail_the_pull_before_anything_is_written(
    s3, tmp_path, local, published, state
) -> None:
    cloud_run_left(s3)
    for uri, text in (
        (f"s3://{BUCKET}/5/matches.jsonl", published),
        (f"{STATE}/models/matches.jsonl", state),
    ):
        if text is None:
            s3.objects.pop(uri)
        else:
            s3.objects[uri] = text
    store = tmp_path / "models" / "5"
    if local is not None:
        store.mkdir(parents=True)
        (store / "matches.jsonl").write_text(local)
    before = tree(tmp_path)
    sync = state_sync(s3, tmp_path)
    with pytest.raises(StateError, match="differ"):
        sync.pull(lambda line: None)
    assert tree(tmp_path) == before
    sync.push(lambda line: None)
    assert not [call for call in s3.calls if "--delete" in call]


@pytest.mark.parametrize(
    ("logs", "latest"),
    [
        ({"local": None, "published": None, "state": None}, None),
        ({"local": "a\n", "published": "a\nb\n", "state": None}, "a\nb\n"),
        ({"local": "a\nb\nc\n", "published": "a\n", "state": "a\nb\n"}, "a\nb\nc\n"),
        ({"local": "", "published": "a\n", "state": "a\n"}, "a\n"),
    ],
)
def test_the_latest_match_log_is_the_longest_that_continues_the_others(logs, latest) -> None:
    assert latest_match_log(logs) == latest


def test_a_local_match_log_longer_than_the_bucket_is_kept(s3, tmp_path) -> None:
    cloud_run_left(s3)
    store = tmp_path / "models" / "5"
    store.mkdir(parents=True)
    longer = s3.objects[f"{STATE}/models/matches.jsonl"] + '{"generation": 2, "attempt": 2}\n'
    (store / "matches.jsonl").write_text(longer)
    state_sync(s3, tmp_path).pull(lambda line: None)
    assert (store / "matches.jsonl").read_text() == longer


def test_a_failed_pull_writes_nothing(s3, tmp_path) -> None:
    cloud_run_left(s3)
    s3.failing.add("list-objects-v2")
    with pytest.raises(StateError, match="AccessDenied"):
        state_sync(s3, tmp_path).pull(lambda line: None)
    assert tree(tmp_path) == {}


def test_the_published_generations_are_those_of_the_listing() -> None:
    listing = {"CommonPrefixes": [{"Prefix": "5/1/"}, {"Prefix": "5/0/"}, {"Prefix": "5/tests/"}]}
    assert published_generations(json.dumps(listing)) == [0, 1]
    assert published_generations("") == []
    with pytest.raises(StateError, match="not JSON"):
        published_generations("<html>")


def test_each_sync_of_a_push_is_limited_as_the_host_limits_it(s3, tmp_path) -> None:
    sync = state_sync(s3, tmp_path)
    sync.pull(lambda line: None)
    pulls = len(s3.calls)
    sync.push(lambda line: None)
    assert s3.timeouts[:pulls] == [None] * pulls
    assert s3.timeouts[pulls:] == [PUSH_SECONDS, PUSH_SECONDS]
    assert PUSH_SECONDS == 60


def test_a_push_that_takes_too_long_is_a_failed_push(tmp_path) -> None:
    # an AWS CLI that answers the pull's calls at once and hangs on a push
    script = "import sys, time; time.sleep(30) if '--delete' in sys.argv else None"
    aws = aws_command(f'{sys.executable} -c "{script}"')
    sync = StateSync(aws, BUCKET, 5, tmp_path / "models", tmp_path / "selfplay", push_seconds=0.5)
    sync.pull(lambda line: None)
    said: list[str] = []
    sync.push(said.append)
    assert said == [
        f"the push to {STATE}/models/ failed: aws s3 sync timed out after 0.5 s",
        f"the push to {STATE}/selfplay/ failed: aws s3 sync timed out after 0.5 s",
    ]
