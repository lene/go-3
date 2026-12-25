"""Compares ways to train a candidate on the same games: which of them learns more?

    uv run python -m go3d_training.bakeoff --size 9 --parent 9 --cache <dir> --out <file>

Every variant starts from the parent's weights and trains on the parent's games as
`train-generation` does, which picks the epoch to keep on a few games of its own; its network is
kept next to `--out`. All variants are then measured on the same `--held-out` games, which no
training has seen. A variant is better than
the recipe in use, the variant `default`, only if the bootstrap interval of its advantage over the
games excludes 0: the positions of a game are not independent, so games are drawn, not positions.
"""

import argparse
import json
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as functional

from go3d_training.checkpoint import load_checkpoint, save_checkpoint
from go3d_training.common import DEFAULT_MODELS, DEFAULT_RECORDS
from go3d_training.network import CONVOLUTIONAL, PolicyValueNetwork
from go3d_training.records import Samples, load_record, record_paths, samples
from go3d_training.store import checkpoint_path
from go3d_training.train import (
    DEFAULT_VALIDATION_SHARE,
    TrainingOptions,
    fit,
    resolve_device,
    successor,
)

FIELDS = ("stones", "moves_played", "previous_pass", "policies", "values")
DEFAULT = "default"
RESAMPLES = 10_000
CONFIDENCE = 0.95


@dataclass(frozen=True)
class Variant:
    """The settings in place of those of the size's recipe (`train.RECIPES`); None keeps them."""

    learning_rate: float | None = None
    policy_head: str | None = None


VARIANTS = {
    DEFAULT: Variant(),
    "learning rate 1e-4": Variant(learning_rate=1e-4),
    "convolutional policy": Variant(policy_head=CONVOLUTIONAL),
    "convolutional, 1e-4": Variant(learning_rate=1e-4, policy_head=CONVOLUTIONAL),
}


@dataclass(frozen=True)
class Games:
    """The samples of games one after the other, game `i` from `starts[i]` to `starts[i + 1]`."""

    samples: Samples
    starts: np.ndarray

    def part(self, first: int, end: int) -> "Games":
        """The games from `first` to before `end`, without a copy."""
        rows = slice(self.starts[first], self.starts[end])
        parts = {field: getattr(self.samples, field)[rows] for field in FIELDS}
        return Games(Samples(**parts), self.starts[first : end + 1] - self.starts[first])


def _game(path_and_size: tuple[Path, int]) -> Samples:
    path, size = path_and_size
    record = load_record(path, size, None)
    return samples(record, record.komi)


def cached_games(paths: list[Path], size: int, cache: Path, workers: int) -> Games:
    """The samples of the records `paths`, kept in files of `cache`: they are larger than the
    memory of a small machine, and are read from the files as training asks for them."""
    index = cache / "games.json"
    names = [path.name for path in paths]
    if not index.is_file() or json.loads(index.read_text())["names"] != names:
        # a directory of the operator's choice, from their own command line
        cache.mkdir(parents=True, exist_ok=True)  # NOSONAR
        lengths: list[int] = []
        shapes: dict[str, tuple[list[int], str]] = {}
        files = {field: (cache / f"{field}.bin").open("wb") for field in FIELDS}
        with ProcessPoolExecutor(workers) as pool:
            for start in range(0, len(paths), 8 * workers):  # so that few games wait in memory
                chunk = [(path, size) for path in paths[start : start + 8 * workers]]
                for part in pool.map(_game, chunk):
                    lengths.append(len(part))
                    for field, file in files.items():
                        array = getattr(part, field)
                        shapes[field] = (list(array.shape[1:]), array.dtype.str)
                        array.tofile(file)
        for file in files.values():
            file.close()
        index.write_text(json.dumps({"names": names, "lengths": lengths, "shapes": shapes}))
    stored = json.loads(index.read_text())
    starts = np.cumsum([0, *stored["lengths"]])
    arrays = {
        field: np.memmap(cache / f"{field}.bin", dtype, "r", shape=(int(starts[-1]), *shape))
        for field, (shape, dtype) in stored["shapes"].items()
    }
    return Games(Samples(**arrays), starts)


def losses_per_game(
    network: PolicyValueNetwork, games: Games, device: torch.device, batch_size: int
) -> np.ndarray:
    """The mean policy and value loss of each game, `[games, 2]`."""
    network.to(device).eval()
    found = []
    with torch.no_grad():
        for start in range(0, len(games.samples), batch_size):
            batch = np.arange(start, min(start + batch_size, len(games.samples)))
            board = torch.from_numpy(games.samples.planes(batch)).to(device)
            policies = torch.from_numpy(games.samples.policies[batch]).to(device)
            values = torch.from_numpy(games.samples.values[batch]).to(device)
            logits, value = network(board)
            policy_losses = -(policies * functional.log_softmax(logits, dim=1)).sum(dim=1)
            value_losses = (value.squeeze(1) - values) ** 2
            found.append(torch.stack([policy_losses, value_losses], dim=1).cpu().numpy())
    network.to("cpu")
    sums = np.add.reduceat(np.concatenate(found).astype(np.float64), games.starts[:-1])
    return np.asarray(sums / np.diff(games.starts)[:, np.newaxis])


def interval(per_game: np.ndarray, seed: int = 0) -> tuple[float, float, float]:
    """The mean of `per_game` and its bootstrap interval at `CONFIDENCE`."""
    rng = np.random.default_rng(seed)
    draws = rng.integers(len(per_game), size=(RESAMPLES, len(per_game)))
    tail = 100 * (1 - CONFIDENCE) / 2
    low, high = np.percentile(per_game[draws].mean(axis=1), [tail, 100 - tail])
    return float(per_game.mean()), float(low), float(high)


def split(games: Games, held_out: int) -> tuple[Games, Games, Games]:
    """The games to train on, to pick the epoch on, and the last `held_out` to measure on."""
    count = len(games.starts) - 1
    rest = count - held_out
    picking = max(1, round(rest * DEFAULT_VALIDATION_SHARE))
    if held_out < 1 or rest - picking < 1:
        raise SystemExit(f"{count} games are too few to hold {held_out} out")
    return (
        games.part(0, rest - picking),
        games.part(rest - picking, rest),
        games.part(rest, count),
    )


def trained(
    parent: PolicyValueNetwork,
    variant: Variant,
    training: Samples,
    picking: Samples,
    options: TrainingOptions,
    device: torch.device,
) -> tuple[PolicyValueNetwork, int]:
    """The network that `variant` makes of `parent`, and the epoch it was kept at."""
    chosen = replace(options, learning_rate=variant.learning_rate, policy_head=variant.policy_head)
    network = successor(parent, chosen)
    _, epoch = fit(network, training, chosen, device, picking)
    return network, epoch


def _versus_default(advantage: np.ndarray) -> str:
    """The advantage of a variant over the default, from that in each game."""
    better, low, high = interval(advantage)
    verdict = "no difference"
    if low > 0:
        verdict = "better"
    elif high < 0:
        verdict = "worse"
    return f"  over default {better:+.4f} [{low:+.4f}, {high:+.4f}] {verdict}"


def report(results: dict[str, list[np.ndarray]], baselines: tuple[float, float]) -> str:
    """The gain of each variant over knowing nothing, and its advantage over the default."""
    lines = []
    usual = np.mean(results[DEFAULT], axis=0) if DEFAULT in results else None
    for name, runs in results.items():
        found = np.mean(runs, axis=0)  # over the seeds, per game
        for column, loss in enumerate(("policy", "value")):
            gain, low, high = interval(baselines[column] - found[:, column])
            line = f"{name:22} {loss:6} gain {gain:+.4f} [{low:+.4f}, {high:+.4f}]"
            if usual is not None and name != DEFAULT:
                line += _versus_default(usual[:, column] - found[:, column])
            lines.append(line)
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else None)
    parser.add_argument("--size", type=int, required=True)
    parser.add_argument("--parent", type=int, required=True)
    parser.add_argument("--models", type=Path, default=DEFAULT_MODELS)
    parser.add_argument("--records", type=Path, default=DEFAULT_RECORDS)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="a .json file of the results")
    parser.add_argument("--held-out", type=int, default=160)
    parser.add_argument("--games", type=int, help="use only so many games")
    parser.add_argument("--seeds", type=int, nargs="+", default=[1, 2])
    parser.add_argument("--variants", nargs="+", choices=VARIANTS, default=list(VARIANTS))
    parser.add_argument("--epochs", type=int, default=TrainingOptions.epochs)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--device", default="cuda")
    return parser


def main(args: list[str] | None = None) -> None:
    given = _parser().parse_args(args)
    paths = record_paths(given.records, given.size, given.parent)
    order = np.random.default_rng(0).permutation(len(paths))[: given.games]
    games = cached_games([paths[i] for i in order], given.size, given.cache, given.workers)
    training, picking, measured = split(games, given.held_out)
    parent = load_checkpoint(checkpoint_path(given.models, given.size, given.parent))
    device = resolve_device(given.device)
    baselines = (measured.samples.uniform_policy_loss(), measured.samples.constant_value_loss())
    runs = json.loads(given.out.read_text()) if given.out.is_file() else {}
    for seed in given.seeds:
        for name in given.variants:
            key = f"{name}/{seed}"
            if key in runs:
                continue  # measured by an earlier run that was stopped
            print(f"--- {name}, seed {seed}", flush=True)
            options = TrainingOptions(
                given.size, given.parent + 1, epochs=given.epochs, seed=seed, device=given.device
            )
            network, epoch = trained(
                parent, VARIANTS[name], training.samples, picking.samples, options, device
            )
            found = losses_per_game(network, measured, device, options.batch_size)
            save_checkpoint(network, given.out.with_name(f"{name} {seed}.pt"))
            runs[key] = {"epoch": epoch, "losses": found.tolist()}
            # a file of the operator's choice, from their own command line
            given.out.write_text(json.dumps(runs))  # NOSONAR
    # only seeds that every variant has, so that all are averaged over the same ones
    results = {
        name: [np.array(runs[f"{name}/{seed}"]["losses"]) for seed in given.seeds]
        for name in given.variants
    }
    print(report(results, baselines))


if __name__ == "__main__":
    main()
