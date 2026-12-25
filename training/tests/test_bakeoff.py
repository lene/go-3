import json
import shutil

import numpy as np
import pytest

from go3d_training import bakeoff
from go3d_training.bakeoff import VARIANTS, cached_games, interval, losses_per_game, main, split
from go3d_training.export import export_generation
from go3d_training.network import NetworkConfig, build_network
from go3d_training.records import load_record, samples
from go3d_training.train import losses

SIZE = 5
SMALL = NetworkConfig(SIZE, blocks=1, channels=4)


@pytest.fixture
def records(fixture_record_path, tmp_path):
    directory = tmp_path / "records" / "5" / "0"
    directory.mkdir(parents=True)
    for n in range(6):
        shutil.copy(fixture_record_path, directory / f"{n}.json")
    return tmp_path / "records"


def test_cached_games_are_the_samples_of_the_records(records, fixture_record_path, tmp_path):
    paths = sorted((records / "5" / "0").iterdir())
    games = cached_games(paths, SIZE, tmp_path / "cache", workers=1)
    again = cached_games(paths, SIZE, tmp_path / "cache", workers=1)
    record = load_record(fixture_record_path, SIZE, 0)
    expected = samples(record, record.komi)
    for found in (games.part(2, 3), again.part(5, 6)):
        for field in ("stones", "moves_played", "previous_pass", "policies", "values"):
            np.testing.assert_array_equal(getattr(found.samples, field), getattr(expected, field))


def test_a_split_shares_no_game(records, tmp_path):
    paths = sorted((records / "5" / "0").iterdir())
    games = cached_games(paths, SIZE, tmp_path / "cache", workers=1)
    parts = split(games, held_out=2)
    assert [len(part.starts) - 1 for part in parts] == [3, 1, 2]
    assert sum(len(part.samples) for part in parts) == len(games.samples)
    with pytest.raises(SystemExit):
        split(games, held_out=5)


def test_the_loss_of_a_game_is_the_mean_over_its_positions(records, tmp_path):
    import torch

    paths = sorted((records / "5" / "0").iterdir())[:2]
    games = cached_games(paths, SIZE, tmp_path / "cache", workers=1)
    network = build_network(SMALL, seed=0)
    found = losses_per_game(network, games, torch.device("cpu"), batch_size=7)
    one = games.part(0, 1).samples
    with torch.no_grad():
        policy, value = losses(
            network,
            torch.from_numpy(one.planes()),
            torch.tensor(one.policies),
            torch.tensor(one.values),
        )
    assert found.shape == (2, 2)
    np.testing.assert_allclose(found[0], [policy.item(), value.item()], rtol=1e-5)
    np.testing.assert_allclose(found[0], found[1], rtol=1e-5)


def test_the_interval_excludes_0_only_for_a_clear_advantage():
    noise = np.random.default_rng(1).normal(size=200)
    mean, low, high = interval(noise - noise.mean())
    assert low < 0 < high
    assert mean == pytest.approx(0)
    assert interval(noise - noise.mean() + 1)[1] > 0


def test_every_variant_is_trained_measured_and_kept(records, tmp_path, capsys, monkeypatch):
    models, out = tmp_path / "models", tmp_path / "out.json"
    export_generation(models, SMALL, generation=0, seed=0)
    args = ["--size", "5", "--parent", "0", "--models", str(models), "--records", str(records)]
    args += ["--cache", str(tmp_path / "cache"), "--out", str(out), "--held-out", "2"]
    args += ["--seeds", "1", "--epochs", "1", "--workers", "1", "--device", "cpu"]
    main(args)
    report = capsys.readouterr().out
    assert set(json.loads(out.read_text())) == {f"{name}/1" for name in VARIANTS}
    assert report.count("over default") == 2 * (len(VARIANTS) - 1)
    # a second run finds every result and trains nothing
    monkeypatch.setattr(bakeoff, "fit", None)
    main(args)
