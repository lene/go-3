import json
import os
import shutil
from pathlib import Path

import numpy as np
import onnx
import onnxruntime
import pytest
import torch

from go3d_training import train as train_module
from go3d_training.checkpoint import load_checkpoint
from go3d_training.encoding import encode
from go3d_training.export import export_generation, write_model
from go3d_training.network import CONVOLUTIONAL, FLAT, NetworkConfig, build_network
from go3d_training.records import load_record, refit_komi, samples
from go3d_training.runs import EPOCH
from go3d_training.store import candidate_dir, checkpoint_path, generation_dir, model_path
from go3d_training.symmetry import IDENTITY, SYMMETRIES, augment
from go3d_training.train import (
    TrainingOptions,
    _parser,
    damp_komi,
    losses,
    main,
    resolve_device,
    successor,
)

SIZE = 5
SMALL = NetworkConfig(SIZE, blocks=1, channels=4)
FAST = ["--epochs", "2", "--batch-size", "32", "--device", "cpu"]


@pytest.fixture
def store(tmp_path) -> Path:
    """A model store with a small generation 0 of size 5 and its checkpoint."""
    models = tmp_path / "models"
    export_generation(models, SMALL, generation=0, seed=0)
    return models


def promote(store: Path, generation: int) -> None:
    """Write generation 0's network as the promoted generation `generation`."""
    network = load_checkpoint(checkpoint_path(store, SIZE, 0))
    write_model(generation_dir(store, SIZE, generation), network, generation, komi=4.5)


def write_records(records: Path, source: Path, generation: int, margins: list[int]) -> None:
    """Copies of the record at `source` as records of `generation`, one per Black-minus-White
    margin, each with the winner its margin gives at the record's komi."""
    data = json.loads(source.read_text())
    directory = records / "5" / str(generation)
    directory.mkdir(parents=True)
    for number, margin in enumerate(margins):
        white = data["score"]["white"]
        winner = "black" if margin > data["komi"] else "white"
        changed = {**data, "generation": generation, "winner": winner}
        changed["score"] = {"black": white + margin, "white": white}
        (directory / f"{number:06d}.json").write_text(json.dumps(changed))


def train(store: Path, records: Path, *extra: str, generation: int = 1) -> None:
    args = ["--size", "5", "--generation", str(generation)]
    main(args + ["--models", str(store), "--records", str(records), *FAST, *extra])


def snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def refused(store: Path, records: Path, capsys, *extra: str, generation: int = 1) -> str:
    """The error of a run that must exit with 2 and leave the store as it was."""
    before = snapshot(store)
    with pytest.raises(SystemExit) as exit_info:
        train(store, records, *extra, generation=generation)
    assert exit_info.value.code == 2
    assert snapshot(store) == before
    assert not (store / "5" / "candidates").exists()
    return capsys.readouterr().err


def test_trains_a_candidate_from_the_fixture(store, fixture_records, fixture_record_path, capsys):
    train(store, fixture_records)
    candidate = candidate_dir(store, SIZE, 1)
    assert candidate == store / "5" / "candidates" / "1"
    files = sorted(path.name for path in candidate.iterdir())
    assert files == ["model.onnx", "model.pt", "training.json"]
    out = capsys.readouterr().out
    assert str(candidate) in out
    # the training dashboard counts a training's epochs by these lines
    epochs = [line for line in out.splitlines() if EPOCH.match(line)]
    assert [EPOCH.match(line).group(1) for line in epochs] == ["1", "2"]
    assert not generation_dir(store, SIZE, 1).exists()

    record = load_record(fixture_record_path, SIZE, 0)
    komi = refit_komi([record.margin], SIZE)
    metadata = {p.key: p.value for p in onnx.load(candidate / "model.onnx").metadata_props}
    assert metadata["generation"] == "1"
    assert metadata["komi"] == str(komi)
    assert metadata["board_size"] == "5"
    assert metadata["blocks"] == "1"
    assert metadata["channels"] == "4"

    session = onnxruntime.InferenceSession(
        candidate / "model.onnx", providers=["CPUExecutionProvider"]
    )
    board = encode(SIZE, [(1, 1, 1)], [(3, 3, 3)], 2, False)[np.newaxis]
    policy, value = session.run(["policy", "value"], {"board": board})
    network = load_checkpoint(candidate / "model.pt")
    with torch.no_grad():
        expected_policy, expected_value = network(torch.from_numpy(board))
    np.testing.assert_allclose(policy, expected_policy.numpy(), atol=1e-5, rtol=0)
    np.testing.assert_allclose(value, expected_value.numpy(), atol=1e-5, rtol=0)


@pytest.mark.parametrize("size", [7, 9])
def test_trains_a_candidate_of_sizes_7_and_9(tmp_path, short_record, size):
    models, records = tmp_path / "models", tmp_path / "records"
    export_generation(models, NetworkConfig(size, blocks=1, channels=4), generation=0, seed=0)
    short_record(records / str(size) / "0", size, 0)
    args = ["--size", str(size), "--generation", "1", "--models", str(models)]
    main([*args, "--records", str(records), *FAST])
    candidate = candidate_dir(models, size, 1)
    metadata = {p.key: p.value for p in onnx.load(candidate / "model.onnx").metadata_props}
    assert metadata["board_size"] == str(size)
    assert metadata["actions"] == str(size**3 + 1)
    assert json.loads((candidate / "training.json").read_text())["samples"] == 3


@pytest.mark.parametrize(
    ("size", "extra", "head", "rate"),
    [
        (7, [], FLAT, 1e-3),
        (9, [], CONVOLUTIONAL, 1e-4),
        (7, ["--policy-head", CONVOLUTIONAL], CONVOLUTIONAL, 1e-3),
        (9, ["--policy-head", FLAT, "--learning-rate", "0.002"], FLAT, 2e-3),
    ],
)
def test_the_recipe_is_that_of_the_size_unless_the_options_name_another(
    tmp_path, short_record, size, extra, head, rate
):
    models, records = tmp_path / "models", tmp_path / "records"
    export_generation(models, NetworkConfig(size, blocks=1, channels=4), generation=0, seed=0)
    short_record(records / str(size) / "0", size, 0)
    args = ["--size", str(size), "--generation", "1", "--models", str(models)]
    main([*args, "--records", str(records), *FAST, *extra])
    metrics = json.loads((candidate_dir(models, size, 1) / "training.json").read_text())
    assert (metrics["policy_head"], metrics["learning_rate"]) == (head, rate)
    assert load_checkpoint(candidate_dir(models, size, 1) / "model.pt").config.policy_head == head


def test_size_9_trains_longer_on_the_moves_and_less_on_the_results():
    def settings(options: TrainingOptions) -> tuple[int, float, float]:
        return options.recipe.epochs, options.recipe.sample_share, options.recipe.value_weight

    assert settings(TrainingOptions(9, 1)) == (2, 0.75, 0.1)
    assert settings(TrainingOptions(7, 1)) == (10, 0.125, 1.0)
    assert settings(TrainingOptions(9, 1, epochs=3, sample_share=0.5, value_weight=1.0)) == (
        3,
        0.5,
        1.0,
    )


def test_the_value_loss_counts_with_its_weight(store, fixture_record_path, tmp_path):
    records = tmp_path / "records"
    write_records(records, fixture_record_path, 0, [-30, -10, 10, 30])
    train(store, records, "--validation-share", "0.25", "--value-weight", "0.1")
    weighted = candidate_dir(store, SIZE, 1)
    metrics = json.loads((weighted / "training.json").read_text())
    assert metrics["value_weight"] == 0.1
    for epoch in metrics["losses"]:
        assert epoch["total"] == pytest.approx(epoch["policy"] + 0.1 * epoch["value"])
        held_out = epoch["validation_policy"] + 0.1 * epoch["validation_value"]
        assert epoch["validation_total"] == pytest.approx(held_out)
    found = load_checkpoint(weighted / "model.pt").state_dict()
    shutil.rmtree(weighted)
    train(store, records, "--validation-share", "0.25")
    full = load_checkpoint(weighted / "model.pt").state_dict()
    assert not all(torch.equal(found[name], full[name]) for name in found)


def test_a_size_without_a_recipe_keeps_the_policy_head_of_the_parent():
    parent = build_network(NetworkConfig(7, 1, 4, policy_head=CONVOLUTIONAL), seed=0)
    network = successor(parent, TrainingOptions(7, 3))
    assert network.config == parent.config
    expected = parent.state_dict()
    assert all(torch.equal(found, expected[name]) for name, found in network.state_dict().items())


def test_a_checkpoint_from_before_the_policy_heads_has_the_flat_one(tmp_path):
    network = build_network(SMALL, seed=0)
    config = {"size": SIZE, "blocks": 1, "channels": 4}
    path = tmp_path / "model.pt"
    torch.save({"config": config, "state_dict": network.state_dict()}, path)
    assert load_checkpoint(path).config == SMALL


def test_metrics(store, fixture_records, fixture_record_path):
    train(store, fixture_records, "--learning-rate", "0.002", "--seed", "7")
    metrics = json.loads((candidate_dir(store, SIZE, 1) / "training.json").read_text())
    record = load_record(fixture_record_path, SIZE, 0)
    assert metrics["generation"] == 1
    assert metrics["parent"] == 0
    assert metrics["old_komi"] == 4.5
    refitted = refit_komi([record.margin], SIZE)
    assert metrics["refitted_komi"] == refitted
    assert metrics["new_komi"] == damp_komi(4.5, refitted, 1)
    assert metrics["komi_step"] == 1
    assert metrics["record_generations"] == [0]
    assert metrics["records"] == 1
    assert metrics["validation_records"] == 0  # one record: none is held out
    assert metrics["samples"] == len(record.moves)
    assert metrics["validation_samples"] == 0
    assert metrics["epochs"] == 2
    assert metrics["sample_share"] == 0.125
    assert metrics["patience"] == 2
    assert metrics["best_epoch"] == 2  # the last, without held-out games
    assert metrics["batch_size"] == 32
    assert metrics["learning_rate"] == 0.002
    assert metrics["seed"] == 7
    assert metrics["device"] == "cpu"
    assert [epoch["epoch"] for epoch in metrics["losses"]] == [1, 2]
    for epoch in metrics["losses"]:
        assert epoch["total"] == pytest.approx(epoch["policy"] + epoch["value"])
    assert metrics["duration_seconds"] > 0


def test_metrics_keys_and_types(store, fixture_records):
    """`training.json` keeps its keys in this order and its values of these types."""
    train(store, fixture_records)
    text = (candidate_dir(store, SIZE, 1) / "training.json").read_text()
    metrics = json.loads(text)
    expected_types = {
        "size": int,
        "generation": int,
        "parent": int,
        "old_komi": float,
        "new_komi": float,
        "refitted_komi": float,
        "komi_step": int,
        "record_generations": list,
        "records": int,
        "validation_records": int,
        "samples": int,
        "validation_samples": int,
        "epochs": int,
        "sample_share": float,
        "patience": int,
        "best_epoch": int,
        "batch_size": int,
        "policy_head": str,
        "learning_rate": float,
        "value_weight": float,
        "weight_decay": float,
        "seed": int,
        "device": str,
        "uniform_policy": type(None),  # one record: none held out
        "value_baseline": type(None),
        "losses": list,
        "duration_seconds": float,
    }
    assert list(metrics) == list(expected_types)
    for key, kind in expected_types.items():
        assert type(metrics[key]) is kind, key
    assert metrics["size"] == SIZE
    assert metrics["weight_decay"] == 1e-4
    assert all(type(generation) is int for generation in metrics["record_generations"])
    held_out = ["validation_policy", "validation_value", "validation_total"]
    for epoch in metrics["losses"]:
        assert list(epoch) == ["epoch", "policy", "value", "total", *held_out]
        assert [type(epoch[key]) for key in ("epoch", "policy", "value", "total")] == [
            int,
            float,
            float,
            float,
        ]
        assert all(epoch[key] is None for key in held_out)  # one record: none held out
    assert text.startswith('{\n  "size": 5,\n')
    assert text.endswith("\n}\n")


def test_losses_fall(store, fixture_records):
    train(
        store, fixture_records, "--epochs", "10", "--learning-rate", "0.01", "--sample-share", "1"
    )
    losses = json.loads((candidate_dir(store, SIZE, 1) / "training.json").read_text())["losses"]
    assert losses[-1]["policy"] < losses[0]["policy"]
    assert losses[-1]["value"] < losses[0]["value"]


def test_same_seed_and_data_give_the_same_weights(tmp_path, fixture_records):
    def trained(name: str, seed: str) -> dict[str, torch.Tensor]:
        models = tmp_path / name
        export_generation(models, SMALL, generation=0, seed=0)
        train(models, fixture_records, "--seed", seed)
        return load_checkpoint(candidate_dir(models, SIZE, 1) / "model.pt").state_dict()

    first, second, other = trained("first", "3"), trained("second", "3"), trained("other", "4")
    assert all(torch.equal(first[name], second[name]) for name in first)
    assert not all(torch.equal(first[name], other[name]) for name in first)


def test_version_1_and_2_records_of_a_game_train_the_same_weights(
    tmp_path, fixture_records, fixture_v1_records
):
    def trained(name: str, records: Path) -> dict[str, torch.Tensor]:
        models = tmp_path / name
        export_generation(models, SMALL, generation=0, seed=0)
        train(models, records, "--seed", "3")
        return load_checkpoint(candidate_dir(models, SIZE, 1) / "model.pt").state_dict()

    from_visits, from_policies = trained("v2", fixture_records), trained("v1", fixture_v1_records)
    assert all(torch.equal(from_visits[name], from_policies[name]) for name in from_visits)


def test_missing_parent_checkpoint(store, fixture_records, capsys):
    checkpoint = checkpoint_path(store, SIZE, 0)
    checkpoint.unlink()
    error = refused(store, fixture_records, capsys)
    assert str(checkpoint) in error
    assert "re-export" in error
    assert "the same --seed, --blocks and --channels" in error


def test_missing_parent_generation(store, fixture_records, capsys):
    error = refused(store, fixture_records, capsys, generation=3)
    assert str(checkpoint_path(store, SIZE, 2)) in error


def test_no_records(store, tmp_path, capsys):
    error = refused(store, tmp_path / "empty", capsys)
    assert "no records" in error


def test_no_records_of_the_parent(store, fixture_records, capsys):
    promote(store, 1)
    error = refused(store, fixture_records, capsys, generation=2)
    assert str(fixture_records / "5" / "1") in error
    assert "refit the komi" in error


def test_invalid_record(store, fixture_record_path, tmp_path, capsys):
    records = tmp_path / "records"
    target = records / "5" / "0" / fixture_record_path.name
    target.parent.mkdir(parents=True)
    data = json.loads(fixture_record_path.read_text())
    data["visits"].pop()
    target.write_text(json.dumps(data))
    shutil.copy(fixture_record_path, target.with_name("000000.json"))
    error = refused(store, records, capsys)
    assert str(target) in error


def test_existing_candidate_is_not_overwritten(store, fixture_records, capsys):
    candidate = candidate_dir(store, SIZE, 1)
    candidate.mkdir(parents=True)
    (candidate / "model.onnx").write_text("earlier")
    before = snapshot(store)
    with pytest.raises(SystemExit) as exit_info:
        train(store, fixture_records)
    assert exit_info.value.code == 2
    assert snapshot(store) == before
    assert str(candidate) in capsys.readouterr().err


def test_existing_promoted_generation_is_not_overwritten(store, fixture_records, capsys):
    promoted = generation_dir(store, SIZE, 1)
    shutil.copytree(generation_dir(store, SIZE, 0), promoted)
    error = refused(store, fixture_records, capsys)
    assert str(promoted) in error


@pytest.mark.parametrize(
    "generation, window, generations",
    [(1, 2, [0]), (2, 2, [0, 1]), (5, 2, [3, 4]), (5, 1, [4]), (2, 5, [0, 1])],
)
def test_record_generations(generation, window, generations):
    options = TrainingOptions(SIZE, generation, window=window)
    assert options.record_generations == generations
    assert options.parent == generation - 1


@pytest.mark.parametrize("size", [11, 13])
def test_sizes_11_and_13_can_be_trained(size):
    assert _parser().parse_args(["--size", str(size), "--generation", "1"]).size == size


def test_other_sizes_are_refused_naming_the_sizes(capsys):
    with pytest.raises(SystemExit):
        _parser().parse_args(["--size", "15", "--generation", "1"])
    assert "5, 7, 9, 11, 13" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ["--size", "15", "--generation", "1"],
        ["--size", "5", "--generation", "0"],
        ["--size", "5", "--generation", "1", "--window", "0"],
        ["--size", "5", "--generation", "1", "--epochs", "0"],
        ["--size", "5", "--generation", "1", "--batch-size", "0"],
        ["--size", "5", "--generation", "1", "--learning-rate", "0"],
        ["--size", "5", "--generation", "1", "--device", "tpu"],
        ["--size", "5", "--generation", "1", "--validation-share", "1"],
        ["--size", "5", "--generation", "1", "--validation-share", "-0.1"],
        ["--size", "5", "--generation", "1", "--sample-share", "0"],
        ["--size", "5", "--generation", "1", "--sample-share", "1.5"],
        ["--size", "5", "--generation", "1", "--komi-step", "-1"],
        ["--size", "5", "--generation", "1", "--patience", "-1"],
    ],
)
def test_bad_arguments_write_nothing(store, fixture_records, capsys, args):
    before = snapshot(store)
    with pytest.raises(SystemExit) as exit_info:
        main(args + ["--models", str(store), "--records", str(fixture_records)])
    assert exit_info.value.code == 2
    assert "error" in capsys.readouterr().err
    assert snapshot(store) == before


def test_cuda_falls_back_to_the_cpu(monkeypatch, capsys):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    assert resolve_device("cuda") == torch.device("cpu")
    assert "CPU" in capsys.readouterr().err
    assert resolve_device("cpu") == torch.device("cpu")


def test_window_trains_on_every_generation_and_refits_from_the_parent(
    store, fixture_record_path, tmp_path
):
    promote(store, 1)
    records = tmp_path / "records"
    write_records(records, fixture_record_path, 0, [-30, -40, -50])
    write_records(records, fixture_record_path, 1, [10, 20])
    train(store, records, "--komi-step", "100", generation=2)
    metrics = json.loads((candidate_dir(store, SIZE, 2) / "training.json").read_text())
    moves = len(load_record(fixture_record_path, SIZE, 0).moves)
    assert metrics["record_generations"] == [0, 1]
    assert metrics["records"] == 5
    assert metrics["validation_records"] == 1
    assert metrics["samples"] == 4 * moves
    assert metrics["validation_samples"] == moves
    assert metrics["new_komi"] == metrics["refitted_komi"] == refit_komi([10, 20], SIZE) == 15.5


def test_komi_moves_at_most_the_komi_step_from_the_parent(store, fixture_record_path, tmp_path):
    promote(store, 1)  # at komi 4.5
    records = tmp_path / "records"
    write_records(records, fixture_record_path, 1, [10, 20])
    train(store, records, generation=2)
    metrics = json.loads((candidate_dir(store, SIZE, 2) / "training.json").read_text())
    assert metrics["refitted_komi"] == 15.5
    assert metrics["new_komi"] == 5.5


@pytest.mark.parametrize(
    "refitted, step, komi",
    [(15.5, 1, 5.5), (-3.5, 1, 3.5), (5.5, 1, 5.5), (0.5, 2, 2.5), (9.5, 0, 4.5)],
)
def test_damp_komi(refitted, step, komi):
    assert damp_komi(4.5, refitted, step) == komi


def test_held_out_games_are_measured_and_the_best_epoch_kept(store, fixture_record_path, tmp_path):
    records = tmp_path / "records"
    write_records(records, fixture_record_path, 0, [-30, -10, 10, 30])
    train(store, records, "--epochs", "4", "--validation-share", "0.25")
    metrics = json.loads((candidate_dir(store, SIZE, 1) / "training.json").read_text())
    assert metrics["validation_records"] == 1
    totals = [epoch["validation_total"] for epoch in metrics["losses"]]
    assert all(isinstance(total, float) for total in totals)
    for epoch in metrics["losses"]:
        assert epoch["validation_total"] == pytest.approx(
            epoch["validation_policy"] + epoch["validation_value"]
        )
    assert metrics["best_epoch"] == 1 + totals.index(min(totals))
    # the four records are one game, so the held-out one has the baselines of that game
    record = load_record(fixture_record_path, SIZE, 0)
    held_out = samples(record, record.komi)
    assert metrics["uniform_policy"] == pytest.approx(held_out.uniform_policy_loss())
    assert metrics["value_baseline"] == pytest.approx(held_out.constant_value_loss())


def test_the_kept_epoch_is_the_one_measured_best(store, fixture_record_path, tmp_path):
    """The candidate's weights are those of the best epoch: trained for just that many epochs,
    the same seed gives the same weights."""
    records = tmp_path / "records"
    write_records(records, fixture_record_path, 0, [-30, -10, 10, 30])
    args = ["--validation-share", "0.25", "--learning-rate", "0.05", "--seed", "2"]
    train(store, records, "--epochs", "6", *args)
    best = json.loads((candidate_dir(store, SIZE, 1) / "training.json").read_text())["best_epoch"]
    kept = load_checkpoint(candidate_dir(store, SIZE, 1) / "model.pt").state_dict()
    shutil.rmtree(candidate_dir(store, SIZE, 1))
    train(store, records, "--epochs", str(best), *args)
    alone = load_checkpoint(candidate_dir(store, SIZE, 1) / "model.pt").state_dict()
    assert all(torch.equal(kept[name], alone[name]) for name in kept)


@pytest.mark.parametrize(
    ("patience", "trained", "best"),
    [(1, 3, 2), (2, 4, 2), (3, 5, 2), (4, 6, 6), (0, 6, 6)],
)
def test_training_stops_after_patience_epochs_without_a_lower_held_out_loss(
    store, fixture_record_path, tmp_path, monkeypatch, patience, trained, best
):
    totals = iter([3.0, 2.0, 2.5, 2.6, 2.7, 1.0])

    def validated(network, losses, validation, batch_size, device):
        return train_module.EpochLosses(
            losses.epoch, losses.policy, losses.value, losses.total, None, None, next(totals)
        )

    monkeypatch.setattr(train_module, "_validated", validated)
    records = tmp_path / "records"
    write_records(records, fixture_record_path, 0, [-30, -10, 10, 30])
    args = ["--epochs", "6", "--validation-share", "0.25", "--patience", str(patience)]
    train(store, records, *args)
    metrics = json.loads((candidate_dir(store, SIZE, 1) / "training.json").read_text())
    assert [epoch["epoch"] for epoch in metrics["losses"]] == list(range(1, trained + 1))
    assert metrics["best_epoch"] == best
    assert metrics["patience"] == patience


def test_no_held_out_games_keeps_the_last_epoch(store, fixture_record_path, tmp_path):
    records = tmp_path / "records"
    write_records(records, fixture_record_path, 0, [-30, -10, 10, 30])
    train(store, records, "--epochs", "3", "--validation-share", "0")
    metrics = json.loads((candidate_dir(store, SIZE, 1) / "training.json").read_text())
    assert metrics["validation_records"] == 0
    assert metrics["samples"] == 4 * len(load_record(fixture_record_path, SIZE, 0).moves)
    assert metrics["best_epoch"] == 3


def test_training_draws_a_seeded_symmetry_per_sample(
    store, fixture_records, fixture_record_path, monkeypatch
):
    received = []

    def recording(planes, policies, indices):
        received.append(indices.copy())
        return augment(planes, policies, indices)

    monkeypatch.setattr(train_module, "augment", recording)
    train(store, fixture_records, "--seed", "5")
    count = len(load_record(fixture_record_path, SIZE, 0).moves)
    rng = np.random.default_rng(5)
    expected = []
    trained = round(count * 0.125)  # the default sample share
    for _ in range(2):  # the epochs of FAST
        order = rng.permutation(count)[:trained]
        symmetries = rng.integers(len(SYMMETRIES), size=count)
        rng.integers(2, size=count)  # the colours
        expected += [symmetries[order[start : start + 32]] for start in range(0, trained, 32)]
    assert len(received) == len(expected)
    for got, want in zip(received, expected, strict=True):
        np.testing.assert_array_equal(got, want)
    identity = SYMMETRIES.index(IDENTITY)
    assert any((indices != identity).any() for indices in received)


def test_every_move_is_trained_as_black_and_as_white(
    store, fixture_record_path, tmp_path, monkeypatch
):
    """Otherwise the network learns two players, and the one whose moves are better runs away:
    on size 9 White led by 5 points in generation 12, by 30 in 13."""
    records = tmp_path / "records"
    write_records(records, fixture_record_path, 0, [31])  # Black by 31 points
    seen = []

    def recording(network, planes, policies, values):
        if network.training:
            moves = (planes[:, 3, 0, 0, 0] * SIZE**3).round().int()
            labels = planes[:, 2, 0, 0, 0]
            rows = zip(moves.tolist(), labels.tolist(), values.tolist(), strict=True)
            seen.extend(rows)
        return losses(network, planes, policies, values)

    monkeypatch.setattr(train_module, "losses", recording)
    train(store, records, "--sample-share", "1", "--epochs", "4")
    # Black's 31 points win whatever the label and the komi; a label is not tied to a colour
    assert all(value == (1.0 if move % 2 == 0 else -1.0) for move, _, value in seen)
    for colour in (0, 1):
        labels = [label for move, label, _ in seen if move % 2 == colour]
        assert 0.35 < sum(labels) / len(labels) < 0.65


def test_failed_write_leaves_no_candidate(store, fixture_records, monkeypatch):
    def failing(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(train_module, "write_model", failing)
    with pytest.raises(OSError, match="disk full"):
        train(store, fixture_records)
    assert list((store / "5" / "candidates").iterdir()) == []


def test_candidate_directory_follows_the_umask(store, fixture_records):
    umask = os.umask(0o022)
    try:
        train(store, fixture_records)
    finally:
        os.umask(umask)
    assert candidate_dir(store, SIZE, 1).stat().st_mode & 0o777 == 0o755


def test_missing_parent_model(store, fixture_records, capsys):
    model = model_path(store, SIZE, 0)
    model.unlink()
    assert str(model) in refused(store, fixture_records, capsys)


def test_parent_checkpoint_of_another_board_size(store, fixture_records, tmp_path, capsys):
    other = export_generation(tmp_path / "other", NetworkConfig(3, 1, 4), generation=0, seed=0)
    shutil.copy(other.with_name("model.pt"), checkpoint_path(store, SIZE, 0))
    assert "board size 3" in refused(store, fixture_records, capsys)


def test_parent_checkpoint_of_another_network(store, fixture_records, tmp_path, capsys):
    other = export_generation(tmp_path / "other", NetworkConfig(SIZE, 2, 4), generation=0, seed=0)
    shutil.copy(other, model_path(store, SIZE, 0))
    error = refused(store, fixture_records, capsys)
    assert "not the same network" in error
    assert "blocks 1 in the checkpoint, 2 in the model" in error


def test_parent_model_of_another_generation(store, fixture_records, capsys):
    shutil.copytree(generation_dir(store, SIZE, 0), generation_dir(store, SIZE, 1))
    error = refused(store, fixture_records, capsys, generation=2)
    assert "generation 1 in the checkpoint, 0 in the model" in error
