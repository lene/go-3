"""Train a candidate for the next generation from the predecessor's weights and its self-play.

Run from `training/`, `train-generation --size <size> --generation 1` trains from the
checkpoint of the promoted generation 0 (`../models/<size>/0/model.pt`) on the records of
generations `1 - window` to 0 (`../selfplay/<size>/<generation>/`), and writes the candidate to
`../models/<size>/candidates/1/`: `model.onnx` with the refitted komi, `model.pt` and
`training.json`. Promotion is not its business: a candidate becomes generation 1 only once it
beats generation 0 in the JVM's `Match`, which `promotion-loop` (`loop.py`) runs.
"""

import argparse
import copy
import json
import os
import shutil
import sys
import time
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as functional

from go3d_training.checkpoint import load_checkpoint

# re-exported: the settings that the other modules share
from go3d_training.common import (  # noqa: F401
    CPU,
    CUDA,
    DEFAULT_MODELS,
    DEFAULT_RECORDS,
    RECIPES,
    TRAINING_SIZES,
    Recipe,
)
from go3d_training.export import (
    DEFAULT_SEED,
    ERROR_EXIT_CODE,
    KOMI_KEY,
    model_metadata,
    write_model,
)
from go3d_training.network import POLICY_HEADS, PolicyValueNetwork, adapted
from go3d_training.records import (
    Record,
    RecordError,
    Samples,
    all_samples,
    load_records,
    refit_komi,
)
from go3d_training.store import (
    CHECKPOINT_FILE_NAME,
    METRICS_FILE_NAME,
    candidate_dir,
    checkpoint_path,
    generation_dir,
    model_path,
    record_dir,
)
from go3d_training.symmetry import SYMMETRIES, augment

DEFAULT_WINDOW = 2
DEFAULT_BATCH_SIZE = 256
# the share of the games held out of training to measure each epoch on. An epoch trains only on
# the recipe's share of the others' positions: a game's positions share one result, so training on
# all of them for every epoch learns the games' results by heart instead of judging positions
DEFAULT_VALIDATION_SHARE = 0.05
# the most the komi moves from the parent's per generation, in points; 0 keeps it
DEFAULT_KOMI_STEP = 1
# the epochs without a lower held-out loss after which training stops; 0 trains all epochs.
# On size 9 the held-out loss was lowest after the first epoch and rose over the other nine.
DEFAULT_PATIENCE = 2
WEIGHT_DECAY = 1e-4
PROGRAM = "train-generation"


class TrainingError(Exception):
    """A training run that cannot start; it has written nothing."""


@dataclass(frozen=True)
class TrainingOptions:
    size: int
    generation: int
    models: Path = DEFAULT_MODELS
    records: Path = DEFAULT_RECORDS
    window: int = DEFAULT_WINDOW
    epochs: int | None = None  # None here and below: that of the size's recipe
    batch_size: int = DEFAULT_BATCH_SIZE
    learning_rate: float | None = None
    policy_head: str | None = None
    validation_share: float = DEFAULT_VALIDATION_SHARE
    sample_share: float | None = None
    value_weight: float | None = None
    komi_step: int = DEFAULT_KOMI_STEP
    patience: int = DEFAULT_PATIENCE
    seed: int = DEFAULT_SEED
    device: str = CUDA

    @property
    def parent(self) -> int:
        return self.generation - 1

    @property
    def recipe(self) -> Recipe:
        """The recipe of the size, with the settings that the options name in place of its own."""
        usual = RECIPES.get(self.size, Recipe())
        return Recipe(
            learning_rate=self.learning_rate or usual.learning_rate,
            policy_head=self.policy_head or usual.policy_head,
            epochs=self.epochs or usual.epochs,
            sample_share=self.sample_share or usual.sample_share,
            value_weight=self.value_weight or usual.value_weight,
        )

    @property
    def record_generations(self) -> list[int]:
        """The generations whose records train the candidate: `generation - window` to the
        parent."""
        return list(range(max(0, self.generation - self.window), self.generation))


@dataclass(frozen=True)
class EpochLosses:
    """The mean losses over the samples of one epoch, and over the held-out samples after it
    (None without held-out games). The totals count the value loss with the recipe's weight."""

    epoch: int
    policy: float
    value: float
    total: float
    validation_policy: float | None = None
    validation_value: float | None = None
    validation_total: float | None = None


@dataclass(frozen=True)
class TrainingData:
    """The samples of a training run at `komi`: the komi refitted from the parent's records,
    `refitted_komi`, moved at most the komi step from the parent's. The number of records they
    come from, those held out of training among them, whose samples are `validation`."""

    komi: float
    refitted_komi: float
    records: int
    validation_records: int
    samples: Samples
    validation: Samples | None


@dataclass(frozen=True)
class TrainingMetrics:
    """The content of `training.json`, in the order of its keys. `uniform_policy` and
    `value_baseline` are the losses on the held-out samples of a network that knows nothing
    (None without held-out games)."""

    size: int
    generation: int
    parent: int
    old_komi: float
    new_komi: float
    refitted_komi: float
    komi_step: int
    record_generations: list[int]
    records: int
    validation_records: int
    samples: int
    validation_samples: int
    epochs: int
    sample_share: float
    patience: int
    best_epoch: int
    batch_size: int
    policy_head: str
    learning_rate: float
    value_weight: float
    weight_decay: float
    seed: int
    device: str
    uniform_policy: float | None
    value_baseline: float | None
    losses: list[EpochLosses]
    duration_seconds: float


def resolve_device(name: str) -> torch.device:
    """`name`, or the CPU with a warning if CUDA is asked for and not available."""
    if name == CUDA and not torch.cuda.is_available():
        print(f"{PROGRAM}: CUDA is not available, training on the CPU", file=sys.stderr)
        return torch.device(CPU)
    return torch.device(name)


def losses(
    network: PolicyValueNetwork, planes: torch.Tensor, policies: torch.Tensor, values: torch.Tensor
) -> tuple[torch.Tensor, torch.Tensor]:
    """The policy cross-entropy against the visit distribution and the value mean squared
    error, each the mean over the batch."""
    logits, value = network(planes)
    policy_loss = -(policies * functional.log_softmax(logits, dim=1)).sum(dim=1).mean()
    value_loss = functional.mse_loss(value.squeeze(1), values)
    return policy_loss, value_loss


def fit(
    network: PolicyValueNetwork,
    samples: Samples,
    options: TrainingOptions,
    device: torch.device,
    validation: Samples | None = None,
) -> tuple[list[EpochLosses], int]:
    """Train `network` on `samples` in place, each epoch on a random `sample_share` of them,
    each under a random symmetry and as a random colour (`_epoch`); the same seed and samples give
    the same weights on the CPU.
    With `validation`, measure it after each epoch and keep the weights of the epoch with the
    lowest total loss on it, else those of the last, and stop after `patience` epochs without
    a lower one. Return the losses of each epoch and the epoch kept; `network` is left on the
    CPU in eval mode."""
    rng = np.random.default_rng(options.seed)
    network.to(device)
    optimizer = torch.optim.AdamW(
        network.parameters(), lr=options.recipe.learning_rate, weight_decay=WEIGHT_DECAY
    )
    history: list[EpochLosses] = []
    best: tuple[float, int, dict[str, torch.Tensor]] | None = None
    for epoch in range(1, options.recipe.epochs + 1):
        network.train()
        trained = _epoch(network, optimizer, samples, options, rng, device, epoch)
        losses_of_epoch = _validated(network, trained, validation, options, device)
        history.append(losses_of_epoch)
        total = losses_of_epoch.validation_total
        if total is not None and (best is None or total < best[0]):
            best = (total, epoch, copy.deepcopy(network.state_dict()))
        if best is not None and options.patience and epoch - best[1] >= options.patience:
            print(f"stopping after epoch {epoch}: the held-out loss was lowest at {best[1]}")
            break
    if best is not None:
        network.load_state_dict(best[2])
    network.to(CPU).eval()
    return history, best[1] if best is not None else options.recipe.epochs


def _validated(
    network: PolicyValueNetwork,
    trained: EpochLosses,
    validation: Samples | None,
    options: TrainingOptions,
    device: torch.device,
) -> EpochLosses:
    """`trained` with the losses on `validation`, measured in eval mode without symmetries."""
    if validation is None:
        return trained
    batch_size = options.batch_size
    network.eval()
    policy_sum = value_sum = 0.0
    with torch.no_grad():
        for start in range(0, len(validation), batch_size):
            batch = np.arange(start, min(start + batch_size, len(validation)))
            policy_loss, value_loss = losses(
                network,
                torch.from_numpy(validation.planes(batch)).to(device),
                torch.from_numpy(validation.policies[batch]).to(device),
                torch.from_numpy(validation.values[batch]).to(device),
            )
            policy_sum += policy_loss.item() * len(batch)
            value_sum += value_loss.item() * len(batch)
    policy, value = policy_sum / len(validation), value_sum / len(validation)
    print(f"epoch {trained.epoch}: held-out policy loss {policy:.4f}, value loss {value:.4f}")
    return replace(
        trained,
        validation_policy=policy,
        validation_value=value,
        validation_total=policy + options.recipe.value_weight * value,
    )


def _epoch(
    network: PolicyValueNetwork,
    optimizer: torch.optim.Optimizer,
    samples: Samples,
    options: TrainingOptions,
    rng: np.random.Generator,
    device: torch.device,
    epoch: int,
) -> EpochLosses:
    """One epoch. Half the samples, drawn at random, have their colours exchanged, so that Black
    and White learn from the same moves. Without it the network is two players, each trained on
    its own moves, and a small lead of one colour grows with every generation."""
    value_weight = options.recipe.value_weight
    count = max(1, round(len(samples) * options.recipe.sample_share))
    order = rng.permutation(len(samples))[:count]
    symmetries = rng.integers(len(SYMMETRIES), size=len(samples))
    exchanged = rng.integers(2, size=len(samples)).astype(bool)
    values = np.where(exchanged, samples.exchanged_values, samples.values)
    policy_sum = value_sum = 0.0
    for start in range(0, count, options.batch_size):
        batch = order[start : start + options.batch_size]
        planes, policies = augment(
            samples.planes(batch, exchanged[batch]), samples.policies[batch], symmetries[batch]
        )
        policy_loss, value_loss = losses(
            network,
            torch.from_numpy(planes).to(device),
            torch.from_numpy(policies).to(device),
            torch.from_numpy(values[batch]).to(device),
        )
        optimizer.zero_grad()
        (policy_loss + value_weight * value_loss).backward()
        optimizer.step()
        policy_sum += policy_loss.item() * len(batch)
        value_sum += value_loss.item() * len(batch)
    policy, value = policy_sum / count, value_sum / count
    result = EpochLosses(epoch, policy, value, policy + value_weight * value)
    print(f"epoch {epoch}: policy loss {policy:.4f}, value loss {value:.4f}")
    return result


def _check_free(options: TrainingOptions) -> None:
    taken = [
        candidate_dir(options.models, options.size, options.generation),
        generation_dir(options.models, options.size, options.generation),
    ]
    for directory in taken:
        if directory.exists():
            raise TrainingError(f"{directory} exists and is not overwritten")


def _parent(options: TrainingOptions) -> tuple[PolicyValueNetwork, float]:
    """The network and the komi of the parent generation."""
    checkpoint = checkpoint_path(options.models, options.size, options.parent)
    if not checkpoint.is_file():
        hint = (
            ": re-export generation 0 with export-generation and the same --seed, --blocks and "
            f"--channels to another --out and copy its {CHECKPOINT_FILE_NAME} here"
            if options.parent == 0
            else ""
        )
        raise TrainingError(f"{checkpoint} is missing{hint}")
    model = model_path(options.models, options.size, options.parent)
    if not model.is_file():
        raise TrainingError(f"{model} is missing")
    network = load_checkpoint(checkpoint)
    if network.config.size != options.size:
        raise TrainingError(f"{checkpoint} is of board size {network.config.size}")
    metadata = model_metadata(model)
    _check_same_network(network, options.parent, metadata, f"{checkpoint} and {model}")
    return network, float(metadata[KOMI_KEY])


def _check_same_network(
    network: PolicyValueNetwork, generation: int, metadata: dict[str, str], names: str
) -> None:
    """Refuse a checkpoint that is not the network of the ONNX model with `metadata`."""
    config = network.config
    expected = {
        "board_size": config.size,
        "blocks": config.blocks,
        "channels": config.channels,
        "generation": generation,
    }
    for key, value in expected.items():
        found = metadata.get(key)
        if found != str(value):
            message = f"{key} {value} in the checkpoint, {found} in the model"
            raise TrainingError(f"{names} are not the same network: {message}")


def successor(parent: PolicyValueNetwork, options: TrainingOptions) -> PolicyValueNetwork:
    """The network to train: the parent's weights, with a new policy head from the seed if the
    recipe has another kind than the parent."""
    head = options.recipe.policy_head or parent.config.policy_head
    return adapted(parent, replace(parent.config, policy_head=head), options.seed)


def _records(options: TrainingOptions) -> list[Record]:
    """The records of the generations of `options`; those of the parent must be among them."""
    records = load_records(options.records, options.size, options.record_generations)
    if not records:
        dirs = [record_dir(options.records, options.size, g) for g in options.record_generations]
        raise TrainingError(f"no records in {', '.join(map(str, dirs))}")
    if not any(record.generation == options.parent for record in records):
        parent_records = record_dir(options.records, options.size, options.parent)
        raise TrainingError(f"no records in {parent_records} to refit the komi from")
    return records


def damp_komi(old: float, refitted: float, step: int) -> float:
    """`refitted`, moved to within `step` points of the parent's komi `old`: a komi that
    swings from generation to generation relabels the games near it each time (a game cut at
    the move limit, where Black has made one move more, ends just above 0 more often)."""
    return min(max(refitted, old - step), old + step)


def _held_out(records: list[Record], options: TrainingOptions) -> list[Record]:
    """The `validation_share` of `records`, at least one but never all of them, chosen by
    the seed; they are taken out of `records`."""
    share = options.validation_share
    count = min(len(records) - 1, max(1, round(len(records) * share))) if share > 0 else 0
    chosen = np.random.default_rng(options.seed).permutation(len(records))[:count]
    return [records.pop(index) for index in sorted(chosen.tolist(), reverse=True)][::-1]


def _training_data(options: TrainingOptions, old_komi: float) -> TrainingData:
    """The samples of the records of `options` at the komi refitted from the parent's records
    and damped, those of the held-out records apart. The records, which hold their planes too,
    are dropped as their samples are taken."""
    records = _records(options)
    margins = [record.margin for record in records if record.generation == options.parent]
    refitted = refit_komi(margins, options.size)
    komi = damp_komi(old_komi, refitted, options.komi_step)
    count = len(records)
    held_out = _held_out(records, options)
    held_out_count = len(held_out)
    validation = all_samples(held_out, komi) if held_out else None
    samples = all_samples(records, komi)
    return TrainingData(komi, refitted, count, held_out_count, samples, validation)


def train_generation(options: TrainingOptions) -> Path:
    """Train the candidate of `options` and write it; return its directory. A TrainingError
    or a RecordError leaves the model store as it was."""
    started = time.monotonic()
    _check_free(options)
    parent, old_komi = _parent(options)
    network = successor(parent, options)
    data = _training_data(options, old_komi)
    device = resolve_device(options.device)
    held_out = data.validation
    history, best_epoch = fit(network, data.samples, options, device, held_out)
    metrics = TrainingMetrics(
        size=options.size,
        generation=options.generation,
        parent=options.parent,
        old_komi=old_komi,
        new_komi=data.komi,
        refitted_komi=data.refitted_komi,
        komi_step=options.komi_step,
        record_generations=options.record_generations,
        records=data.records,
        validation_records=data.validation_records,
        samples=len(data.samples),
        validation_samples=len(held_out) if held_out is not None else 0,
        epochs=options.recipe.epochs,
        sample_share=options.recipe.sample_share,
        patience=options.patience,
        best_epoch=best_epoch,
        batch_size=options.batch_size,
        policy_head=network.config.policy_head,
        learning_rate=options.recipe.learning_rate,
        value_weight=options.recipe.value_weight,
        weight_decay=WEIGHT_DECAY,
        seed=options.seed,
        device=device.type,
        uniform_policy=held_out.uniform_policy_loss() if held_out is not None else None,
        value_baseline=held_out.constant_value_loss() if held_out is not None else None,
        losses=history,
        duration_seconds=time.monotonic() - started,
    )
    return _write_candidate(options, network, data.komi, metrics)


def _write_candidate(
    options: TrainingOptions, network: PolicyValueNetwork, komi: float, metrics: TrainingMetrics
) -> Path:
    """Write the candidate to a hidden directory next to its own, then rename it, so that a
    failure leaves no partial candidate."""
    target = candidate_dir(options.models, options.size, options.generation)
    target.parent.mkdir(parents=True, exist_ok=True)
    # mkdir, unlike mkdtemp (always 0700), gives the directory the mode the umask allows
    staging = target.parent / f".{options.generation}-{uuid.uuid4().hex}"
    staging.mkdir()
    try:
        write_model(staging, network, options.generation, komi)
        (staging / METRICS_FILE_NAME).write_text(json.dumps(asdict(metrics), indent=2) + "\n")
        os.rename(staging, target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return target


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"{value} is not 1 or more")
    return value


def _positive_float(text: str) -> float:
    value = float(text)
    if not value > 0:
        raise argparse.ArgumentTypeError(f"{value} is not above 0")
    return value


def _share(text: str) -> float:
    value = float(text)
    if not 0 < value <= 1:
        raise argparse.ArgumentTypeError(f"{value} is not above 0 and at most 1")
    return value


def _held_out_share(text: str) -> float:
    value = float(text)
    if not 0 <= value < 1:
        raise argparse.ArgumentTypeError(f"{value} is not 0 or more and below 1")
    return value


def _non_negative_int(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError(f"{value} is below 0")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Train a candidate for <generation> from the promoted generation before it "
        "and write it to <models>/<size>/candidates/<generation>/.",
    )
    sizes = ", ".join(map(str, TRAINING_SIZES))
    parser.add_argument("--size", type=int, required=True, choices=TRAINING_SIZES, help=sizes)
    parser.add_argument("--generation", type=_positive_int, required=True, help="1 or more")
    parser.add_argument("--models", type=Path, default=DEFAULT_MODELS, help="the model store")
    parser.add_argument(
        "--records", type=Path, default=DEFAULT_RECORDS, help="the self-play records"
    )
    parser.add_argument(
        "--window", type=_positive_int, default=DEFAULT_WINDOW, help="generations of records"
    )
    parser.add_argument("--epochs", type=_positive_int, help="default: 2 on size 9, else 10")
    parser.add_argument("--batch-size", type=_positive_int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument(
        "--learning-rate", type=_positive_float, help="default: 0.0001 on size 9, else 0.001"
    )
    parser.add_argument(
        "--policy-head",
        choices=POLICY_HEADS,
        help="default: convolutional on size 9, else the parent's; another kind than the "
        "parent's starts from new weights",
    )
    parser.add_argument(
        "--validation-share",
        type=_held_out_share,
        default=DEFAULT_VALIDATION_SHARE,
        help="the share of the games held out to measure each epoch on; 0 holds out none",
    )
    parser.add_argument(
        "--sample-share",
        type=_share,
        help="the share of the training positions each epoch trains on (default: 0.75 on size 9, "
        "else 0.125)",
    )
    parser.add_argument(
        "--value-weight",
        type=_positive_float,
        help="the weight of the value loss next to the policy loss (default: 0.1 on size 9, "
        "else 1)",
    )
    parser.add_argument(
        "--komi-step",
        type=_non_negative_int,
        default=DEFAULT_KOMI_STEP,
        help="the most the komi moves from the parent's, in points; 0 keeps it",
    )
    parser.add_argument(
        "--patience",
        type=_non_negative_int,
        default=DEFAULT_PATIENCE,
        help="stop after this many epochs without a lower held-out loss; 0 trains all epochs",
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument(
        "--device", choices=(CUDA, CPU), default=CUDA, help="cuda falls back to the CPU"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    # every option of the parser is a field of TrainingOptions under the same name
    options = TrainingOptions(**vars(args))
    try:
        target = train_generation(options)
    except (TrainingError, RecordError) as error:
        parser.exit(ERROR_EXIT_CODE, f"{PROGRAM}: error: {error}\n")
    print(f"wrote {target}")


if __name__ == "__main__":
    main()
