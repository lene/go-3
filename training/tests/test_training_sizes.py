"""The copies of `common.TRAINING_SIZES` outside Python, which follow it: the engine's
`Cli.Sizes`, and the Terraform variable `training_sizes` that the host role's model prefixes and
the public status page's cards come from. The dashboard takes the list from `/api/defaults`."""

import re
from pathlib import Path

from go3d_training.common import TRAINING_SIZES

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "engine/src/main/scala/go3d/engine/Cli.scala"
TERRAFORM = ROOT / "infra/terraform/go3d-readonly"
SIZES = list(TRAINING_SIZES)


def _numbers(text: str) -> list[int]:
    return [int(number) for number in re.findall(r"\d+", text)]


def _match(pattern: str, path: Path) -> re.Match[str]:
    found = re.search(pattern, path.read_text(), re.DOTALL)
    assert found is not None, f"{path} has no match of {pattern}"
    return found


def test_the_list_holds_the_sizes_that_can_be_started() -> None:
    assert SIZES == [5, 7, 9, 11, 13]


def test_every_copy_outside_python_follows_the_list() -> None:
    cli = _numbers(_match(r"val Sizes: List\[Int\] = List\(([^)]*)\)", CLI)[1])
    assert cli == SIZES, f"Cli.Sizes is {cli}"
    variable = r'variable "training_sizes" \{.*?default\s*=\s*\[([^\]]*)\]'
    default = _numbers(_match(variable, TERRAFORM / "variables.tf")[1])
    assert default == SIZES, f"the Terraform default of training_sizes is {default}"
    # the host role's model prefixes and the status page come from the variable: status.tf
    # renders the page's template with it, into the data-sizes that the page's script reads
    _match(r'\[for size in var\.training_sizes : "\$\{size\}/\*"\]', TERRAFORM / "training.tf")
    _match(r"training_sizes = jsonencode\(var\.training_sizes\)", TERRAFORM / "status.tf")
    _match(r'data-sizes="\$\{training_sizes\}"', TERRAFORM / "status/index.html")
