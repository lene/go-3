"""cloud-run: one `promotion-loop` run on the cheapest usable GPU spot host in the cloud.

Run from `training/` with the operator's AWS profile, e.g.
`cloud-run --commit <sha> --hours 9 -- --size 7 --promotions 1`. The launcher

- looks for a training host of the run's size that still runs in any enabled region, and
  launches nothing if there is one: one host runs per size, the size read from its run id;
- finds the cheapest current spot offer of a usable instance type over all enabled regions and
  their availability zones (x86_64, an NVIDIA GPU with 6 GiB or more, 4 vCPUs and 16 GiB or
  more, a family the Deep Learning Base GPU AMI supports, a default VPC and a spot G quota of at
  least the type's vCPUs), prints the top offers and its choice. The cheapest is the one with
  the lowest cost per game; offers of one cost go by
  AWS's spot placement score of their zone, the best first, since a reclaim follows capacity,
  not price, and a relaunch after a reclaim leaves out the zone the run was reclaimed in;
- reserves `--hours` times the spot max price, which it fixes at launch, plus the hourly rates
  of the root volume and the public IPv4 address, and refuses a run over the per-run limit or
  one that takes this month's costs over the monthly limit. Both limits are SSM parameters of
  the Terraform stack; the month's costs are a ledger in the model bucket,
  `training/ledger/<yyyy-mm>.jsonl`, to which lines are only ever appended: a reservation
  before the launch, and a settlement of 0 USD if the launch fails, when the next offers are
  tried. The training dashboard settles a run that ended with its cost; the month counts the
  settled cost of a settled run and the reservation of any other (`month_cost`). Every append
  is conditional on the ledger it read and checked, so two launches at once never both pass a
  limit that only one of them fits;
- starts one host with an instant EC2 Fleet request per region and GPU, in which AWS picks the
  offer with the most spare capacity at the lowest price, instead of trying the offers one by
  one; the host's user data (`cloud_bootstrap.sh`) arms the deadline first, then clones
  the repository at the commit, pulls the size's promoted generations from the model bucket
  and the loop's state that an earlier run left in `training/state/<size>/`, runs the loop with
  the arguments after `--` and `--bucket <model bucket>`, mirrors that state back and uploads
  its log to `training/logs/<run id>.log` (also on a spot interruption notice) and powers off,
  which terminates the host;
- schedules, outside the host, its termination shortly after the deadline (EventBridge
  Scheduler), for a host whose user data never gets as far as the power-off.

All AWS calls go through the AWS CLI (no boto3), behind an injectable runner for the tests.
"""

import argparse
import base64
import contextlib
import json
import math
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from typing import Any, NoReturn

from go3d_training import loop
from go3d_training.store import MODEL_FILE_NAME

PROGRAM = "cloud-run"
FAILURE_EXIT_CODE = 1
DEFAULT_ENVIRONMENT = "prod"
# the Terraform stacks: production and staging.tfvars
ENVIRONMENTS = (DEFAULT_ENVIRONMENT, "staging")
# the region of the Terraform stack, which holds the model bucket and the limit parameters
DEFAULT_STACK_REGION = "eu-central-1"
DEFAULT_REPOSITORY = "https://github.com/lene/go-3.git"
# the spot max price over the current price: room for the price to rise before AWS interrupts
# the host, paid for with a higher reservation
DEFAULT_PRICE_FACTOR = 1.2
TOP_OFFERS = 5
# the offers that a launch tries: with room for the T4 after every L4 offer of a region
LAUNCH_OFFERS = 10
# how many times as fast as a T4 (g4dn) the GPU of a family plays, as docs/host-evaluation.md
# measured it for size 7; a family that is not here was not measured and counts as a T4
SPEEDS = {"g6": 2.9, "gr6": 2.9}
# a spot bid is kept to a hundredth of a cent, like the max price that AWS is given
BID_STEPS_PER_USD = 10_000
BID_REFUSAL = "the spot bid must be a number above 0"
# get-spot-placement-scores takes this many regions at most: those of the cheapest offers go
SCORE_REGIONS = 10
# a score is the likelihood that one host, in one zone, gets capacity
SCORE_CAPACITY = 1

# Deep Learning Base OSS Nvidia Driver GPU AMI (Ubuntu 24.04): NVIDIA driver, CUDA 13
AMI_PARAMETER = (
    "/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id"
)
# the G families that the AMI's release notes list as supported; its P families count against
# another spot quota than the G quota below
AMI_FAMILIES = ("g4dn", "g5", "g6", "g6e", "g6f", "g7", "g7e", "gr6", "gr6f")
ARCHITECTURE = "x86_64"
GPU_MANUFACTURER = "NVIDIA"
MIN_GPU_MIB = 6 * 1024
MIN_VCPUS = 4
MIN_MEMORY_MIB = 16 * 1024
# "All G and VT Spot Instance Requests", in vCPUs per region
SPOT_G_QUOTA = "L-3819A6DF"
PRODUCT = "Linux/UNIX"
ROOT_VOLUME_GIB = 100
# what a host costs besides the instance, per hour: its gp3 root volume and its public IPv4
# address (us-east-1 rates; other regions differ by a few percent). Transfers between regions,
# a few tens of MB per run, are not counted.
GP3_USD_PER_GIB_MONTH = 0.08
HOURS_PER_MONTH = 730
PUBLIC_IPV4_USD_PER_HOUR = 0.005
OVERHEAD_USD_PER_HOUR = (
    ROOT_VOLUME_GIB * GP3_USD_PER_GIB_MONTH / HOURS_PER_MONTH + PUBLIC_IPV4_USD_PER_HOUR
)
# the termination outside the host comes this long after the deadline, which the host keeps
TERMINATE_GRACE = timedelta(minutes=10)
TERMINATE_TARGET = "arn:aws:scheduler:::aws-sdk:ec2:terminateInstances"
DELETE_GROUP_TARGET = "arn:aws:scheduler:::aws-sdk:autoscaling:deleteAutoScalingGroup"
# the most hosts that may follow the first one of a run
MAX_RELAUNCHES = 20

SECURITY_GROUP = "go3d-training"
# how an instant EC2 Fleet request picks among its offers: the lowest price among the pools with
# the most spare capacity, which AWS says are reclaimed least
FLEET_STRATEGY = "price-capacity-optimized"
# the launch template of a fleet request is named after the run and the group, and deleted
# after the request
TEMPLATE_PREFIX = "go3d-training"
# the tag that marks a training host, whatever the environment; its value is the run id
RUN_TAG = "go3d-training-run"
ACTIVE_STATES = ("pending", "running", "shutting-down", "stopping", "stopped")
LEDGER_PREFIX = "training/ledger"
LOG_PREFIX = "training/logs"
# training/control/<run id>/stop: a host that sees it stops its loop as on a spot interruption;
# state.json: what the dashboards keep of the run; relaunch: the claim of its relaunch;
# training/control/queue.json: the launches that the dashboards queued for a busy size
CONTROL_PREFIX = "training/control"
STOP_MARKER = "stop"
STATE_FILE = "state.json"
RELAUNCH_CLAIM = "relaunch"
QUEUE_FILE = "queue.json"
# a conditional write that finds the object changed reads it again, this many times at most
WRITE_ATTEMPTS = 10
# what S3 answers to a conditional write whose condition failed, or that raced another one
PRECONDITION_ERRORS = ("PreconditionFailed", "ConditionalRequestConflict")
NO_SUCH_KEY = "NoSuchKey"
BOOTSTRAP = "cloud_bootstrap.sh"
# EC2's limit on user data before its base64 encoding
USER_DATA_LIMIT = 16 * 1024
COMMIT = re.compile("[0-9a-f]{7,40}")


class CloudError(Exception):
    """A run that cannot be launched: an AWS call failed, or a limit or a check refuses it."""


class LaunchFailed(CloudError):
    """An attempt to launch on one offer that started no host and holds no reservation."""


Aws = Callable[[Sequence[str], str | None], str]
"""Runs `aws <args>` with `stdin` as its input and returns its output, or raises a CloudError."""

Clock = Callable[[], datetime]

Writer = Callable[[str], None]
"""Takes one line of what the launcher reports, without its line end."""


def _stdout(line: str) -> None:
    print(line, flush=True)


def aws_cli(profile: str | None) -> Aws:
    """The AWS CLI with the named profile, or with the default credential chain if None."""
    prefix = ["aws", *(["--profile", profile] if profile else [])]

    def run(args: Sequence[str], stdin: str | None = None) -> str:
        try:
            result = subprocess.run(
                [*prefix, *args], input=stdin, capture_output=True, text=True, check=False
            )
        except OSError as error:
            raise CloudError(f"the AWS CLI could not start: {error}") from error
        if result.returncode != 0:
            raise CloudError(f"aws {' '.join(args[:2])}: {result.stderr.strip()}")
        return result.stdout

    return run


def call(aws: Aws, region: str, service: str, operation: str, *args: str) -> Any:
    """The JSON answer of `aws <service> <operation> <args>` in `region`."""
    output = aws([service, operation, *args, "--region", region, "--output", "json"], None)
    return json.loads(output) if output.strip() else {}


@dataclass(frozen=True)
class RunOptions:
    commit: str
    hours: float
    loop_args: tuple[str, ...]
    size: int
    environment: str = DEFAULT_ENVIRONMENT
    stack_region: str = DEFAULT_STACK_REGION
    repository: str = DEFAULT_REPOSITORY
    price_factor: float = DEFAULT_PRICE_FACTOR
    # the spot bid in USD/h: the max price of every offer, and none dearer is tried
    max_price: float | None = None
    # the only instance type or GPU (such as L4) whose offers are tried, every usable one without
    instance_type: str | None = None
    # how many hosts may follow the first one, each after a spot reclaim; with any, the run is an
    # Auto Scaling group (`start_group`)
    relaunches: int = 0
    profile: str | None = None
    dry_run: bool = False

    @property
    def suffix(self) -> str:
        """Appended to the names of the stack, as `local.name_suffix` in Terraform."""
        return "" if self.environment == DEFAULT_ENVIRONMENT else f"-{self.environment}"

    @property
    def training_name(self) -> str:
        """The name of the instance role and profile, and of the hosts."""
        return f"go3d-training{self.suffix}"

    @property
    def terminate_role(self) -> str:
        """The role that the termination schedule assumes (training.tf)."""
        return f"go3d-training-terminate{self.suffix}"


@dataclass(frozen=True)
class InstanceSpec:
    name: str
    vcpus: int
    memory_mib: int
    gpu_mib: int
    gpu: str


@dataclass(frozen=True)
class Offer:
    region: str
    zone: str
    # the zone's id, the same zone in every account, by which AWS gives the placement scores
    zone_id: str
    subnet: str
    vpc: str
    spec: InstanceSpec
    price: float
    image_id: str
    root_device: str
    # AWS's spot placement score of the zone, 1 to 10, the higher the likelier its capacity: for
    # one host of any of the offered types, not of this offer's type alone
    score: int | None = None

    def describe(self) -> str:
        spec = self.spec
        hardware = f"{spec.vcpus} vCPUs, {spec.memory_mib // 1024} GiB, {spec.gpu}"
        gpu = f"{spec.gpu_mib // 1024} GiB"
        score = "no placement score" if self.score is None else f"placement score {self.score}"
        price = f"{self.price:.4f} USD/h"
        return f"{spec.name} in {self.zone} ({hardware} {gpu}; {score}) at {price}"


@dataclass(frozen=True)
class Survey:
    """The usable offers of a region, what it excluded, and the AWS errors among that."""

    region: str
    offers: tuple[Offer, ...] = ()
    exclusions: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class Host:
    region: str
    instance_id: str
    instance_type: str
    state: str
    run_id: str

    @property
    def size(self) -> int | None:
        """The size of its run, from the run id; None if the run id has none."""
        return loop.run_size(self.run_id)

    def describe(self) -> str:
        where = f"{self.instance_type} in {self.region}"
        return f"training host {self.instance_id} ({where}, run {self.run_id}) is {self.state}"


@dataclass(frozen=True)
class Limits:
    run_usd: float
    month_usd: float


@dataclass(frozen=True)
class Reservation:
    """What a run may cost at most: `hours` at the spot max price plus the hourly overhead;
    `hours` runs to the termination by the schedule, `TERMINATE_GRACE` after the deadline."""

    hours: float
    max_price: float
    overhead: float = OVERHEAD_USD_PER_HOUR

    @property
    def usd(self) -> float:
        return self.hours * (self.max_price + self.overhead)

    def describe(self) -> str:
        rates = f"{self.max_price:.4f} USD/h spot max plus {self.overhead:.4f} USD/h overhead"
        return f"{self.usd:.2f} USD ({self.hours:.2f} h at {rates})"


def instance_spec(description: dict[str, Any]) -> InstanceSpec | str:
    """The spec of a usable instance type, or why it is not usable."""
    name = description["InstanceType"]
    family = name.split(".")[0]
    gpus = [
        gpu
        for gpu in description.get("GpuInfo", {}).get("Gpus", [])
        if gpu.get("Manufacturer") == GPU_MANUFACTURER
    ]
    gpu_mib = max((gpu["MemoryInfo"]["SizeInMiB"] for gpu in gpus), default=0)
    vcpus = description["VCpuInfo"]["DefaultVCpus"]
    memory_mib = description["MemoryInfo"]["SizeInMiB"]
    architectures = description.get("ProcessorInfo", {}).get("SupportedArchitectures", [])
    if family not in AMI_FAMILIES:
        return f"{name}: family {family} is not one the AMI supports"
    if ARCHITECTURE not in architectures:
        return f"{name}: not {ARCHITECTURE}"
    if not gpus:
        return f"{name}: no {GPU_MANUFACTURER} GPU"
    if gpu_mib < MIN_GPU_MIB:
        return f"{name}: {gpu_mib} MiB of GPU memory, under {MIN_GPU_MIB}"
    if vcpus < MIN_VCPUS:
        return f"{name}: {vcpus} vCPUs, under {MIN_VCPUS}"
    if memory_mib < MIN_MEMORY_MIB:
        return f"{name}: {memory_mib} MiB of memory, under {MIN_MEMORY_MIB}"
    return InstanceSpec(name, vcpus, memory_mib, gpu_mib, gpus[0].get("Name", "GPU"))


def survey_region(aws: Aws, region: str, now: datetime) -> Survey:
    """The usable spot offers of `region`; an AWS error excludes the region."""
    try:
        return _survey(aws, region, now)
    except CloudError as error:
        reason = f"{region}: {error}"
        return Survey(region, exclusions=(reason,), errors=(reason,))


def _survey(aws: Aws, region: str, now: datetime) -> Survey:
    default = ("Name=is-default,Values=true",)
    vpcs = call(aws, region, "ec2", "describe-vpcs", "--filters", *default).get("Vpcs", [])
    if not vpcs:
        return Survey(region, exclusions=(f"{region}: no default VPC",))
    vpc = vpcs[0]["VpcId"]
    quota = _spot_quota(aws, region)
    if quota < MIN_VCPUS:
        return Survey(region, exclusions=(f"{region}: spot G quota of {quota:g} vCPUs",))
    specs, exclusions = _usable_types(aws, region, quota)
    if not specs:
        return Survey(region, exclusions=(*exclusions, f"{region}: no usable instance type"))
    subnets = _default_subnets(aws, region, vpc)
    if not subnets:
        return Survey(region, exclusions=(*exclusions, f"{region}: no default subnet in {vpc}"))
    image_id, root_device = image(aws, region)
    prices = _spot_prices(aws, region, sorted(specs), now)
    offers = tuple(
        Offer(region, zone, *subnets[zone], vpc, specs[name], price, image_id, root_device)
        for (name, zone), price in prices.items()
        if zone in subnets
    )
    if not offers:
        exclusions = (*exclusions, f"{region}: no spot price in a zone with a default subnet")
    return Survey(region, offers, exclusions)


def _spot_quota(aws: Aws, region: str) -> float:
    quota = ("--service-code", "ec2", "--quota-code", SPOT_G_QUOTA)
    return float(call(aws, region, "service-quotas", "get-service-quota", *quota)["Quota"]["Value"])


def _usable_types(
    aws: Aws, region: str, quota: float
) -> tuple[dict[str, InstanceSpec], tuple[str, ...]]:
    """The usable instance types of `region` within its spot G quota, and the others' reasons."""
    patterns = ",".join(f"{family}.*" for family in AMI_FAMILIES)
    filters = (
        f"Name=instance-type,Values={patterns}",
        f"Name=processor-info.supported-architecture,Values={ARCHITECTURE}",
        "Name=supported-usage-class,Values=spot",
    )
    answer = call(aws, region, "ec2", "describe-instance-types", "--filters", *filters)
    results = [instance_spec(description) for description in answer.get("InstanceTypes", [])]
    specs = [result for result in results if isinstance(result, InstanceSpec)]
    over = [spec for spec in specs if spec.vcpus > quota]
    reasons = [result for result in results if isinstance(result, str)] + [
        f"{region}: {spec.name} needs {spec.vcpus} vCPUs, over the spot G quota of {quota:g}"
        for spec in over
    ]
    return {spec.name: spec for spec in specs if spec not in over}, tuple(reasons)


def _default_subnets(aws: Aws, region: str, vpc: str) -> dict[str, tuple[str, str]]:
    """The zone id and the default subnet of each availability zone of the default VPC `vpc`."""
    filters = (f"Name=vpc-id,Values={vpc}", "Name=default-for-az,Values=true")
    subnets = call(aws, region, "ec2", "describe-subnets", "--filters", *filters)
    return {
        subnet["AvailabilityZone"]: (subnet["AvailabilityZoneId"], subnet["SubnetId"])
        for subnet in subnets["Subnets"]
    }


def _spot_prices(
    aws: Aws, region: str, types: Sequence[str], now: datetime
) -> dict[tuple[str, str], float]:
    """The current spot price of each (instance type, availability zone) that has one."""
    answer = call(
        aws,
        region,
        "ec2",
        "describe-spot-price-history",
        *("--instance-types", *types, "--product-descriptions", PRODUCT),
        *("--start-time", now.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    latest = sorted(answer.get("SpotPriceHistory", []), key=lambda entry: entry["Timestamp"])
    return {
        (entry["InstanceType"], entry["AvailabilityZone"]): float(entry["SpotPrice"])
        for entry in latest
    }


def active_hosts(aws: Aws, region: str) -> list[Host]:
    """The training hosts of `region` that are not terminated; an AWS error is not a 'none'."""
    filters = (
        f"Name=tag-key,Values={RUN_TAG}",
        f"Name=instance-state-name,Values={','.join(ACTIVE_STATES)}",
    )
    try:
        answer = call(aws, region, "ec2", "describe-instances", "--filters", *filters)
    except CloudError as error:
        raise CloudError(f"cannot check for a training host in {region}: {error}") from error
    instances = [i for reservation in answer["Reservations"] for i in reservation["Instances"]]
    return [_host(region, instance) for instance in instances]


def _host(region: str, instance: dict[str, Any]) -> Host:
    tags = {tag["Key"]: tag["Value"] for tag in instance.get("Tags", [])}
    return Host(
        region,
        instance["InstanceId"],
        instance["InstanceType"],
        instance["State"]["Name"],
        tags.get(RUN_TAG, "?"),
    )


def ranked(surveys: Iterable[Survey], scores: Mapping[str, int] | None = None) -> list[Offer]:
    """All offers with the placement score of their zone id in `scores`, the cheapest per game
    first, for every size since a reclaim no longer loses the games being played. Offers of one
    cost go by
    score, the best first and those without one last, then by region, zone and type, for a
    stable choice: a better score never buys a dearer offer."""
    known = scores or {}
    offers = [
        replace(offer, score=known.get(offer.zone_id))
        for survey in surveys
        for offer in survey.offers
    ]
    return sorted(offers, key=_rank)


def _rank(offer: Offer) -> tuple[float, bool, int, str, str, str]:
    cost = (offer.price + OVERHEAD_USD_PER_HOUR) / SPEEDS.get(offer.spec.name.split(".")[0], 1.0)
    unscored = offer.score is None
    return (cost, unscored, -(offer.score or 0), offer.region, offer.zone, offer.spec.name)


def within_limits(
    offers: Sequence[Offer], options: RunOptions, limits: Limits, month_usd: float
) -> list[Offer]:
    """The offers whose reservation the limits allow; the refusal of the cheapest if none is."""
    kept = []
    for offer in offers:
        try:
            check_limits(reserve(offer, options), limits, month_usd)
        except CloudError:
            continue
        kept.append(offer)
    if not kept:
        cheapest = min(offers, key=lambda offer: offer.price)
        check_limits(reserve(cheapest, options), limits, month_usd)
    return kept


def placement_scores(aws: Aws, surveys: Iterable[Survey]) -> dict[str, int]:
    """AWS's spot placement score of each zone id of the surveyed regions that have offers, for
    one host of any type that they offer, asked in one call: of the `SCORE_REGIONS` regions with
    the cheapest offers if there are more, named in sorted order, so that a change of prices
    alone makes no new request configuration (AWS limits those per 24 hours). A failed call, or
    an answer with no score, is a CloudError."""
    offers = ranked(surveys)
    regions = list(dict.fromkeys(offer.region for offer in offers))[:SCORE_REGIONS]
    if not regions:
        return {}
    types = sorted({offer.spec.name for offer in offers if offer.region in regions})
    answer = call(
        aws,
        regions[0],
        "ec2",
        "get-spot-placement-scores",
        *("--instance-types", *types, "--target-capacity", str(SCORE_CAPACITY)),
        *("--single-availability-zone", "--region-names", *sorted(regions)),
    )
    entries = answer.get("SpotPlacementScores", []) if isinstance(answer, dict) else []
    scores = {
        entry["AvailabilityZoneId"]: entry["Score"]
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(entry.get("AvailabilityZoneId"), str)
        and isinstance(entry.get("Score"), int)
    }
    if not scores:
        raise CloudError("AWS gave no score")
    return scores


def scores_or_reason(aws: Aws, surveys: Sequence[Survey]) -> tuple[dict[str, int], str | None]:
    """The placement scores of the surveyed zones, or none and the line on why: then offers of
    one price go by region, zone and type. A failure never refuses a plan."""
    try:
        return placement_scores(aws, surveys), None
    except (CloudError, ValueError) as error:
        return {}, f"no placement scores: {error}; offers of one price go by region, zone and type"


def max_price(price: float, factor: float) -> float:
    """The spot max price for the current `price`, rounded up to a hundredth of a cent."""
    return math.ceil(round(price * factor * 10_000, 6)) / 10_000


def spot_bid(value: float) -> float | None:
    """`value` as a spot bid in USD/h, rounded down to a hundredth of a cent; None if it is not
    a finite number above 0 then."""
    steps = round(value * BID_STEPS_PER_USD, 6)
    if not 0 < steps < math.inf:
        return None
    return math.floor(steps) / BID_STEPS_PER_USD or None


def under_bid(offers: Sequence[Offer], bid: float | None) -> list[Offer]:
    """The offers at or below the spot bid, all of them without one; a refusal if none is."""
    if bid is None:
        return list(offers)
    kept = [offer for offer in offers if offer.price <= bid]
    if not kept:
        cheapest = f"the cheapest is {min(o.price for o in offers):.4f} USD/h"
        raise CloudError(f"no spot offer at or below the bid of {bid:.4f} USD/h; {cheapest}")
    return kept


def only_type(surveys: Sequence[Survey], name: str) -> list[Survey]:
    """The surveys with their offers of `name` only, an instance type or a GPU such as L4; a
    refusal if none is."""
    kept = [
        replace(survey, offers=tuple(o for o in survey.offers if name in (o.spec.name, o.spec.gpu)))
        for survey in surveys
    ]
    if not any(survey.offers for survey in kept):
        usable = ", ".join(sorted({o.spec.name for survey in surveys for o in survey.offers}))
        raise CloudError(f"no usable spot offer of {name}; the usable types are {usable}")
    return kept


def without_reclaimed(
    offers: Sequence[Offer], reclaimed: tuple[str | None, str | None], out: Writer
) -> list[Offer]:
    """The offers but the `reclaimed` one, the zone and instance type that the run of a relaunch
    was reclaimed from; that one too if no other is usable. The zone's other types stay, since
    each has its own spot capacity."""
    zone, name = reclaimed
    kept = [offer for offer in offers if (offer.zone, offer.spec.name) != reclaimed]
    if not kept:
        out(f"{PROGRAM}: only the reclaimed {name} in {zone} is usable: relaunching there")
        return list(offers)
    if len(kept) < len(offers):
        out(f"{PROGRAM}: leaves out {name} in {zone}, which the run was reclaimed from")
    return kept


def check_limits(reservation: Reservation, limits: Limits, month_usd: float) -> None:
    """Refuse a run over the per-run limit, or one that takes the month's cost (`month_cost`)
    over its limit. This is the one limit check, of `cloud-run` and of the dashboard."""
    if reservation.usd > limits.run_usd:
        run_limit = f"the per-run limit of {limits.run_usd:.2f} USD"
        raise CloudError(f"the run reserves {reservation.describe()}, over {run_limit}")
    month = month_usd + reservation.usd
    if month > limits.month_usd:
        sums = f"{month_usd:.2f} USD settled or reserved this month plus {reservation.usd:.2f} USD"
        over = f"{month:.2f} USD, over the monthly limit of {limits.month_usd:.2f} USD"
        raise CloudError(f"{sums} for the run is {over}")


def limit_parameters(options: RunOptions) -> tuple[str, str]:
    """The SSM parameters of the per-run and the monthly limit (training.tf)."""
    prefix = f"/go3d{options.suffix}/training"
    return f"{prefix}/run-limit-usd", f"{prefix}/month-limit-usd"


def read_limits(aws: Aws, options: RunOptions) -> Limits:
    names = limit_parameters(options)
    answer = call(aws, options.stack_region, "ssm", "get-parameters", "--names", *names)
    values = {parameter["Name"]: parameter["Value"] for parameter in answer.get("Parameters", [])}
    missing = [name for name in names if name not in values]
    if missing:
        stack = "apply the Terraform stack first"
        raise CloudError(
            f"no SSM parameter {', '.join(missing)} in {options.stack_region}: {stack}"
        )
    try:
        return Limits(*(float(values[name]) for name in names))
    except ValueError as error:
        raise CloudError(f"a limit parameter is not a number: {error}") from error


def status_parameter(options: RunOptions) -> str:
    """The SSM parameter that names the bucket of the public status page (status.tf)."""
    return f"/go3d{options.suffix}/training/status-bucket"


def status_bucket(aws: Aws, options: RunOptions) -> str | None:
    """The bucket of the public status page, None if the stack has none (yet)."""
    names = ("--names", status_parameter(options))
    answer = call(aws, options.stack_region, "ssm", "get-parameters", *names)
    values = [parameter.get("Value") for parameter in answer.get("Parameters", [])]
    return str(values[0]) if values and values[0] else None


def write_month_limit(aws: Aws, options: RunOptions, usd: float) -> None:
    """Set the monthly limit's SSM parameter, which `read_limits` reads, to `usd`. Terraform sets
    only its first value (training.tf); the dashboard checks a new one (`set_month_limit`)."""
    _, name = limit_parameters(options)
    value = str(int(usd)) if usd.is_integer() else repr(usd)
    args = ("--name", name, "--value", value, "--type", "String", "--overwrite")
    call(aws, options.stack_region, "ssm", "put-parameter", *args)


def account_id(aws: Aws, options: RunOptions) -> str:
    return str(call(aws, options.stack_region, "sts", "get-caller-identity")["Account"])


def model_bucket(account: str, options: RunOptions) -> str:
    """The stack's model bucket, named as `local.model_bucket_name` names it."""
    return f"go3d-models-{account}-{options.stack_region}{options.suffix}"


# the training dashboard's action that exports and publishes the generation 0 of a size
CREATE_GENERATION_ZERO = "create generation 0"


def generation_zero_key(size: int) -> str:
    """The key of the model of a size's generation 0 in the bucket, which a host pulls first."""
    return f"{size}/0/{MODEL_FILE_NAME}"


def exists(aws: Aws, bucket: str, region: str, key: str) -> bool:
    """Whether the bucket has an object at `key`."""
    listing = call(aws, region, "s3api", "list-objects-v2", "--bucket", bucket, "--prefix", key)
    return key in [entry["Key"] for entry in listing.get("Contents", [])]


def check_generation_zero(aws: Aws, bucket: str, options: RunOptions) -> None:
    """Refuse a run whose size has no generation 0 in the bucket for the host to pull."""
    key = generation_zero_key(options.size)
    if not exists(aws, bucket, options.stack_region, key):
        create = (
            f"{CREATE_GENERATION_ZERO} on the training dashboard, or publish it (PublishModels)"
        )
        raise CloudError(f"no generation 0 at s3://{bucket}/{key}: {create}")


def ledger_key(now: datetime) -> str:
    return f"{LEDGER_PREFIX}/{now:%Y-%m}.jsonl"


# objects that are written conditionally: the ledger, and the run state and claims of the
# dashboards


def precondition_failed(error: CloudError) -> bool:
    """Whether a conditional write failed because the object changed since it was read."""
    return any(code in str(error) for code in PRECONDITION_ERRORS)


def get_object(aws: Aws, bucket: str, region: str, key: str) -> tuple[str, str] | None:
    """The text of the object at `key` and its ETag, None if there is none."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "object"
        try:
            answer = call(
                aws, region, "s3api", "get-object", "--bucket", bucket, "--key", key, str(path)
            )
        except CloudError as error:
            if NO_SUCH_KEY in str(error):
                return None
            raise
        return path.read_text(), str(answer["ETag"])


def put_object(aws: Aws, bucket: str, region: str, key: str, text: str, etag: str | None) -> str:
    """Write `text` at `key` if the object there still has `etag`, or if there is none for an
    `etag` of None, and return the new ETag; a failed condition is a CloudError that
    `precondition_failed` names."""
    condition = ("--if-none-match", "*") if etag is None else ("--if-match", etag)
    with tempfile.TemporaryDirectory() as folder:
        body = Path(folder) / "body"
        body.write_text(text)
        location = ("--bucket", bucket, "--key", key, "--body", str(body))
        answer = call(aws, region, "s3api", "put-object", *location, *condition)
    return str(answer.get("ETag", ""))


@dataclass(frozen=True)
class Rewritten:
    """An object after `rewrite`: its text, and its new ETag if `rewrite` wrote it."""

    text: str
    etag: str | None = None


def rewrite(
    aws: Aws, bucket: str, region: str, key: str, change: Callable[[str], str | None]
) -> Rewritten:
    """Write `change` of the object at `key` (empty if there is none), conditional on the object
    that `change` saw; if another writer changed it in between, it is read and changed again.
    `change` writes nothing by returning None, and refuses the write by raising."""
    for _ in range(WRITE_ATTEMPTS):
        found = get_object(aws, bucket, region, key)
        text, etag = found if found is not None else ("", None)
        changed = change(text)
        if changed is None:
            return Rewritten(text)
        try:
            return Rewritten(changed, put_object(aws, bucket, region, key, changed, etag))
        except CloudError as error:
            if not precondition_failed(error):
                raise
    raise CloudError(f"s3://{bucket}/{key} changed {WRITE_ATTEMPTS} times while it was written")


# the ledger


def read_ledger(aws: Aws, bucket: str, region: str, key: str) -> tuple[str, str | None]:
    """The ledger at `key` and its ETag, empty and None if the month has none yet."""
    found = get_object(aws, bucket, region, key)
    return found if found is not None else ("", None)


def is_settlement(line: dict[str, Any]) -> bool:
    """Whether a ledger line settles a run's reservation, `{"run_id", "settled_usd",
    "settled_at"}`, rather than reserves it (a run's entry, which has its `launched_at`)."""
    return "settled_usd" in line and "launched_at" not in line


@dataclass(frozen=True)
class Booking:
    """A reservation of the ledger, and the latest line that settled it, if any."""

    entry: dict[str, Any]
    settlement: dict[str, Any] | None = None

    @property
    def usd(self) -> float:
        """What the reservation counts in the month: its settled cost, else all of it."""
        if self.settlement is not None:
            return float(self.settlement["settled_usd"])
        return float(self.entry["reserved_usd"])

    @property
    def released(self) -> bool:
        """Whether it is the reservation of a launch attempt that started no host: settled at 0."""
        return self.settlement is not None and float(self.settlement["settled_usd"]) == 0


def bookings(lines: Iterable[dict[str, Any]]) -> list[Booking]:
    """The reservations of ledger lines in order, each with its latest settlement. A settlement
    settles the latest reservation of its run above it: the failed offers of a launch share
    its run id, each settled at 0, and the offer that launched is settled on its own."""
    booked: list[Booking] = []
    latest: dict[str, int] = {}
    for line in lines:
        if is_settlement(line):
            run_id = line.get("run_id")
            index = latest.get(run_id) if isinstance(run_id, str) else None
            if index is not None:
                booked[index] = replace(booked[index], settlement=line)
            continue
        if isinstance(line.get("run_id"), str):
            latest[line["run_id"]] = len(booked)
        booked.append(Booking(line))
    return booked


@dataclass(frozen=True)
class MonthCost:
    """The costs of a month's ledger: the reservations of the runs that launched, what the
    settled ones cost, and the month's figure that the limit is checked against, the settled
    cost of a settled run and the reservation of any other."""

    reserved_usd: float
    settled_usd: float
    usd: float


def _valid_usd(usd: Any) -> bool:
    """Whether a ledger amount is a finite number of USD, 0 or more (not a boolean)."""
    if not isinstance(usd, int | float) or isinstance(usd, bool):
        return False
    return math.isfinite(usd) and usd >= 0


def valid_settlement(line: dict[str, Any]) -> bool:
    """Whether a settlement names its run and settles it at a finite number of USD, 0 or more;
    any other, with a negative, NaN or missing cost among them, is no entry of the ledger."""
    return isinstance(line.get("run_id"), str) and _valid_usd(line.get("settled_usd"))


def _ledger_lines(ledger: str) -> list[dict[str, Any]]:
    """The lines of a ledger; a line that is not a reservation or a settlement fails."""
    lines = []
    try:
        for text in ledger.splitlines():
            if not text:
                continue
            line = json.loads(text)
            if is_settlement(line):
                if not valid_settlement(line):
                    raise ValueError(f"a settlement without a run id or a cost: {text}")
            elif not _valid_usd(line["reserved_usd"]):
                raise ValueError(f"a reservation without a cost: {text}")
            lines.append(line)
    except (ValueError, KeyError, TypeError) as error:
        raise CloudError(f"the ledger has a line that is not an entry: {error}") from error
    return lines


def month_cost(ledger: str) -> MonthCost:
    """The costs of a month's ledger; a line that is not an entry fails."""
    booked = bookings(_ledger_lines(ledger))
    launched = [booking for booking in booked if not booking.released]
    return MonthCost(
        reserved_usd=sum(float(booking.entry["reserved_usd"]) for booking in launched),
        settled_usd=sum(booking.usd for booking in launched if booking.settlement is not None),
        usd=sum(booking.usd for booking in booked),
    )


def _appended(ledger: str, line: dict[str, Any]) -> str:
    start = ledger if not ledger or ledger.endswith("\n") else f"{ledger}\n"
    return f"{start}{json.dumps(line)}\n"


def settlement(run_id: str, usd: float, at: datetime) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "settled_usd": round(usd, 4),
        "settled_at": at.strftime(loop.LOG_TIME),
    }


def settle(aws: Aws, bucket: str, region: str, key: str, settled: dict[str, Any]) -> bool:
    """Append the settlement line `settled` to the ledger at `key`, unless the latest
    reservation of its run is settled already or there is none; whether it was appended."""

    def change(ledger: str) -> str | None:
        booked = bookings(_ledger_lines(ledger))
        own = [booking for booking in booked if booking.entry.get("run_id") == settled["run_id"]]
        if not own or own[-1].settlement is not None:
            return None
        return _appended(ledger, settled)

    return rewrite(aws, bucket, region, key, change).etag is not None


def ensure_security_group(aws: Aws, region: str, vpc: str, tags: list[dict[str, str]]) -> str:
    """The id of the security group `go3d-training` of `vpc`, created without ingress if new."""
    filters = (f"Name=vpc-id,Values={vpc}", f"Name=group-name,Values={SECURITY_GROUP}")
    groups = call(aws, region, "ec2", "describe-security-groups", "--filters", *filters)
    if groups.get("SecurityGroups"):
        return str(groups["SecurityGroups"][0]["GroupId"])
    specification = json.dumps([{"ResourceType": "security-group", "Tags": tags}])
    created = call(
        aws,
        region,
        "ec2",
        "create-security-group",
        *("--group-name", SECURITY_GROUP, "--vpc-id", vpc),
        *("--description", "go3d training hosts: no ingress, SSM Session Manager only"),
        *("--tag-specifications", specification),
    )
    return str(created["GroupId"])


def image(aws: Aws, region: str) -> tuple[str, str]:
    """The id and root device of the latest AMI in `region`."""
    parameter = call(aws, region, "ssm", "get-parameter", "--name", AMI_PARAMETER)
    image_id = str(parameter["Parameter"]["Value"])
    images = call(aws, region, "ec2", "describe-images", "--image-ids", image_id)
    if not images.get("Images"):
        raise CloudError(f"no image {image_id}")
    return image_id, str(images["Images"][0]["RootDeviceName"])


@dataclass(frozen=True)
class HostSettings:
    """What the bootstrap script of a host gets from the launcher."""

    bucket: str
    bucket_region: str
    run_id: str
    commit: str
    repository: str
    deadline: int
    size: int
    # the bucket the host writes the size's public status to, none without it
    status_bucket: str | None = None
    # the Auto Scaling group of the host, none for a run of one host, and the hosts it may start
    group: str | None = None
    max_hosts: int = 1


def _without_comments(script: str) -> str:
    """The bootstrap without its comment lines, which EC2's limit on user data leaves no room
    for; the script has no here-document or multi-line string in which a `#` line is text."""
    return "".join(
        line for line in script.splitlines(keepends=True) if not line.lstrip().startswith("#")
    )


def user_data(settings: HostSettings, loop_args: Sequence[str]) -> str:
    """The bootstrap script without its comments, with the settings and the loop arguments in
    front of it."""
    script = files("go3d_training").joinpath(BOOTSTRAP).read_text()
    body = _without_comments(script.split("\n", 1)[1] if script.startswith("#!") else script)
    values = {
        "BUCKET": settings.bucket,
        "BUCKET_REGION": settings.bucket_region,
        "RUN_ID": settings.run_id,
        "COMMIT": settings.commit,
        "REPOSITORY": settings.repository,
        "DEADLINE": str(settings.deadline),
        "SIZE": str(settings.size),
        "STATUS_BUCKET": settings.status_bucket or "",
        "GROUP": settings.group or "",
        "MAX_HOSTS": str(settings.max_hosts),
    }
    assignments = [f"{name}={shlex.quote(value)}" for name, value in values.items()]
    header = ["#!/bin/bash", f"# settings of run {settings.run_id}, written by {PROGRAM}"]
    text = "\n".join([*header, *assignments, f"set -- {shlex.join(loop_args)}", body])
    if len(text.encode()) > USER_DATA_LIMIT:
        raise CloudError(f"the user data has more than the {USER_DATA_LIMIT} bytes EC2 accepts")
    return text


def launch_template_data(
    offer: Offer, options: RunOptions, group: str, tags: list[dict[str, str]], script: str
) -> dict[str, Any]:
    """What every host of a fleet request shares, its launch template: no SSH key, terminated
    by its own power-off. The instance type, subnet and max price are the request's overrides;
    the spot market is the request's, since a fleet refuses a template that names one."""
    volume = {
        "DeleteOnTermination": True,
        "VolumeSize": ROOT_VOLUME_GIB,
        "VolumeType": "gp3",
        "Encrypted": True,
    }
    return {
        "ImageId": offer.image_id,
        "SecurityGroupIds": [group],
        "IamInstanceProfile": {"Name": options.training_name},
        "InstanceInitiatedShutdownBehavior": "terminate",
        "BlockDeviceMappings": [{"DeviceName": offer.root_device, "Ebs": volume}],
        "MetadataOptions": {"HttpTokens": "required"},
        "TagSpecifications": [
            {"ResourceType": kind, "Tags": tags} for kind in ("instance", "volume")
        ],
        # a launch template takes it encoded, unlike run-instances, which the CLI encodes
        "UserData": base64.b64encode(script.encode()).decode(),
    }


def fleet_request(
    group: Sequence[tuple[Offer, Reservation]], template: str, token: str
) -> dict[str, Any]:
    """An instant EC2 Fleet request of one spot host of the template, on any of the offers of
    `group`, each at its own max price. AWS picks the offer with the most spare capacity at the
    lowest price (`price-capacity-optimized`), instead of trying them in turn as run-instances
    did; `token` makes a retry of the same attempt launch no second host."""
    overrides = [
        {
            "InstanceType": offer.spec.name,
            "SubnetId": offer.subnet,
            "MaxPrice": f"{reservation.max_price:.4f}",
        }
        for offer, reservation in group
    ]
    return {
        "ClientToken": token,
        "Type": "instant",
        "SpotOptions": {
            "AllocationStrategy": FLEET_STRATEGY,
            "InstanceInterruptionBehavior": "terminate",
        },
        "TargetCapacitySpecification": {
            "TotalTargetCapacity": 1,
            "DefaultTargetCapacityType": "spot",
        },
        "LaunchTemplateConfigs": [
            {
                "LaunchTemplateSpecification": {"LaunchTemplateId": template, "Version": "$Latest"},
                "Overrides": overrides,
            }
        ],
    }


def fleet_groups(offers: Sequence[Offer]) -> list[list[Offer]]:
    """The offers in order, as the groups that one fleet request each tries: the neighbours of
    one region and one GPU. A request is of one region, and within one GPU the cheapest per
    hour is the cheapest per game, so AWS's choice by price keeps the ranking by cost per game;
    an L4 group goes before the T4 group of its region where the ranking has it so."""
    groups: list[list[Offer]] = []
    for offer in offers:
        last = groups[-1][-1] if groups else None
        if last is not None and (last.region, last.spec.gpu) == (offer.region, offer.spec.gpu):
            groups[-1].append(offer)
        else:
            groups.append([offer])
    return groups


def _tags(options: RunOptions, run_id: str) -> list[dict[str, str]]:
    values = {
        "Name": options.training_name,
        "Project": "go3d",
        "Environment": options.environment,
        RUN_TAG: run_id,
        "go3d-commit": options.commit,
    }
    return [{"Key": key, "Value": value} for key, value in values.items()]


def enabled_regions(aws: Aws, options: RunOptions) -> list[str]:
    """The regions the account has enabled: EC2 lists only those."""
    answer = call(aws, options.stack_region, "ec2", "describe-regions")
    return sorted(region["RegionName"] for region in answer["Regions"])


@dataclass(frozen=True)
class Plan:
    """The offers to try, the cheapest first, and what the first one was checked against: the
    limits and the month's ledger as it was then. Each launch attempt reads the ledger again."""

    account: str
    bucket: str
    bucket_region: str
    offers: tuple[Offer, ...]
    limits: Limits
    ledger_key: str
    ledger: str
    # the hosts of the run's size that still run, if the plan was made to be queued behind them
    busy: tuple[Host, ...] = ()
    # the bucket of the public status page, which the host writes its size's status to
    status_bucket: str | None = None


@dataclass(frozen=True)
class Run:
    """What every launch attempt of a run shares."""

    run_id: str
    now: datetime
    deadline: int
    script: str


def reserve(offer: Offer, options: RunOptions) -> Reservation:
    """The reservation of `offer` up to its termination by the schedule, after the deadline: at
    the spot bid, or without one at the offer's price times the price factor."""
    hours = options.hours + TERMINATE_GRACE / timedelta(hours=1)
    bid = options.max_price
    return Reservation(hours, max_price(offer.price, options.price_factor) if bid is None else bid)


def run_reservation(offers: Sequence[Offer], options: RunOptions) -> Reservation:
    """What a run on `offers` reserves first: with relaunches, at the dearest offer of its Auto
    Scaling group, any of which AWS may take, else at the first offer."""
    if not options.relaunches:
        return reserve(offers[0], options)
    of_group = [reserve(offer, options) for offer in fleet_groups(offers)[0]]
    return max(of_group, key=lambda reservation: reservation.usd)


def survey(aws: Aws, regions: Sequence[str], now: datetime) -> list[Survey]:
    """The surveys of `regions`, made at the same time."""
    with ThreadPoolExecutor(max_workers=max(len(regions), 1)) as pool:
        return list(pool.map(lambda r: survey_region(aws, r, now), regions))


def running_hosts(aws: Aws, regions: Sequence[str]) -> list[Host]:
    """The training hosts of `regions` that are not terminated, and the groups that wait for one,
    asked at the same time."""

    def of_region(region: str) -> list[Host]:
        hosts = active_hosts(aws, region)
        runs = {host.run_id for host in hosts}
        return hosts + [group for group in active_groups(aws, region) if group.run_id not in runs]

    with ThreadPoolExecutor(max_workers=max(len(regions), 1)) as pool:
        return [host for found in pool.map(of_region, regions) for host in found]


def same_size(hosts: Iterable[Host], size: int) -> list[Host]:
    """The hosts that block a run of `size`: those of its size, and any whose size is unknown."""
    return [host for host in hosts if host.size in (size, None)]


def plan_run(
    options: RunOptions,
    aws: Aws,
    now: datetime,
    out: Writer = _stdout,
    queue_ok: bool = False,
    reclaimed: tuple[str | None, str | None] | None = None,
) -> Plan:
    """The usable offers, at or below the spot bid if there is one, if no training host of the
    run's size runs and the limits allow the cheapest one. With `queue_ok`, a running host of
    the size is no refusal but the plan's `busy`, for a launch that waits for it to end (the
    dashboard's queue). A relaunch after a spot reclaim names the zone and instance type of the
    host as `reclaimed`, an offer that is left out unless it is the only usable one."""
    account = account_id(aws, options)
    bucket = model_bucket(account, options)
    limits = read_limits(aws, options)
    check_generation_zero(aws, bucket, options)
    regions = enabled_regions(aws, options)
    hosts = same_size(running_hosts(aws, regions), options.size)
    if hosts and not queue_ok:
        raise CloudError("; ".join(host.describe() for host in hosts))
    surveys = survey(aws, regions, now)
    if not any(survey.offers for survey in surveys):
        excluded = sorted({reason for survey in surveys for reason in survey.exclusions})
        raise CloudError("no usable spot offer; excluded:\n  " + "\n  ".join(excluded))
    if options.instance_type is not None:
        surveys = only_type(surveys, options.instance_type)
    scores, no_scores = scores_or_reason(aws, surveys)
    if no_scores is not None:
        out(f"{PROGRAM}: {no_scores}")
    offers = under_bid(ranked(surveys, scores), options.max_price)
    if options.max_price is not None:
        out(f"{PROGRAM}: spot bid {options.max_price:.4f} USD/h: no dearer offer is tried")
    if reclaimed is not None:
        offers = without_reclaimed(offers, reclaimed, out)
    for line in offers_text(offers, surveys):
        out(line)
    key = ledger_key(now)
    ledger, _ = read_ledger(aws, bucket, options.stack_region, key)
    month = month_cost(ledger).usd
    top = tuple(within_limits(offers, options, limits, month)[:LAUNCH_OFFERS])
    reservation = run_reservation(top, options)
    month_text = f"{month + reservation.usd:.2f} of {limits.month_usd:.2f} USD this month"
    out(f"{PROGRAM}: choice: {top[0].describe()} in {top[0].region}")
    out(f"{PROGRAM}: reserves {reservation.describe()}, {month_text}")
    status = _status_bucket_or_none(aws, options, out)
    return Plan(
        account, bucket, options.stack_region, top, limits, key, ledger, tuple(hosts), status
    )


def _status_bucket_or_none(aws: Aws, options: RunOptions, out: Writer) -> str | None:
    """The status bucket for the host, None without one (a stack before status.tf); a run
    without one only has no public status."""
    try:
        return status_bucket(aws, options)
    except CloudError as error:
        out(f"{PROGRAM}: the host writes no public status: {error}")
        return None


def host_run_id(now: datetime, size: int, commit: str) -> str:
    """The run id of a host launched at `now` for `size` from `commit`."""
    return loop.run_id(now, size, commit[:7])


def start_host(
    options: RunOptions, aws: Aws, now: datetime, plan: Plan, out: Writer = _stdout
) -> str:
    """Launch the host on the first group of offers that starts one and return its instance id.

    The offers go in groups of one region and GPU (`fleet_groups`), one instant EC2 Fleet
    request each, of which AWS launches the offer with the most spare capacity at the lowest
    price. Each group is recorded in the ledger before its request, at its highest reservation,
    checked against the limits on the ledger as the append reads it; a request that starts no
    host settles its entry at 0 USD, and the next group is tried.
    """
    run = _run(options, now, plan)
    attempts = []
    for index, offers in enumerate(fleet_groups(plan.offers)):
        group = [(offer, reserve(offer, options)) for offer in offers]
        where = "; ".join(offer.describe() for offer in offers)
        try:
            offer, instance_id, chosen = _launch_group(options, aws, plan, run, (index, group))
            _schedule_or_terminate(options, aws, (plan, run), offer.region, instance_id, out)
        except LaunchFailed as failure:
            attempts.append(f"{where} in {offers[0].region}: {failure}")
            out(f"{PROGRAM}: launch failed: {attempts[-1]}")
            continue
        if chosen is not None:
            out(f"{PROGRAM}: AWS chose {offer.describe()}")
            # only now that the host has its termination schedule: a failure here leaves the
            # group's reservation, which is at least the chosen one, and no host without an end
            try:
                _record_chosen(aws, plan, run, chosen)
            except CloudError as error:
                out(f"{PROGRAM}: the ledger keeps the group's higher reservation: {error}")
        for line in launched_text(instance_id, offer.region, plan.bucket, run):
            out(line)
        return instance_id
    raise CloudError("every launch failed:\n  " + "\n  ".join(attempts))


def _run(options: RunOptions, now: datetime, plan: Plan, group: str | None = None) -> Run:
    """The run that starts at `now`, with the user data of its hosts, those of `group` if any."""
    run_id = host_run_id(now, options.size, options.commit)
    deadline = int((now + timedelta(hours=options.hours)).timestamp())
    settings = HostSettings(
        bucket=plan.bucket,
        bucket_region=options.stack_region,
        run_id=run_id,
        commit=options.commit,
        repository=options.repository,
        deadline=deadline,
        size=options.size,
        status_bucket=plan.status_bucket,
        group=group,
        max_hosts=options.relaunches + 1,
    )
    script = user_data(settings, [*options.loop_args, "--bucket", plan.bucket])
    return Run(run_id, now, deadline, script)


def start(options: RunOptions, aws: Aws, now: datetime, plan: Plan, out: Writer = _stdout) -> str:
    """Start the run: with relaunches as an Auto Scaling group, else as one host. Returns the
    name of the group or the instance id."""
    launcher = start_group if options.relaunches else start_host
    return launcher(options, aws, now, plan, out)


def group_name(run_id: str) -> str:
    return f"{TEMPLATE_PREFIX}-{run_id}"


def group_request(
    group: Sequence[tuple[Offer, Reservation]], template: str, name: str, tags: list[dict[str, str]]
) -> dict[str, Any]:
    """An Auto Scaling group of at most one spot host of the template, of any type and in any
    zone of the offers of `group`, at their highest max price. It is created empty: it gets its
    host once its ends are set. Without Capacity Rebalancing (the default), the next host starts
    after the reclaimed one is gone, so that never two run."""
    distribution = {
        "OnDemandBaseCapacity": 0,
        "OnDemandPercentageAboveBaseCapacity": 0,
        "SpotAllocationStrategy": FLEET_STRATEGY,
        "SpotMaxPrice": f"{max(reservation.max_price for _, reservation in group):.4f}",
    }
    types = dict.fromkeys(offer.spec.name for offer, _ in group)
    return {
        "AutoScalingGroupName": name,
        "MinSize": 0,
        "MaxSize": 1,
        "DesiredCapacity": 0,
        "VPCZoneIdentifier": ",".join(sorted({offer.subnet for offer, _ in group})),
        "MixedInstancesPolicy": {
            "LaunchTemplate": {
                "LaunchTemplateSpecification": {"LaunchTemplateId": template, "Version": "$Latest"},
                "Overrides": [{"InstanceType": each} for each in types],
            },
            "InstancesDistribution": distribution,
        },
        "Tags": [
            {
                **tag,
                "ResourceId": name,
                "ResourceType": "auto-scaling-group",
                # the template tags the hosts, and their volumes too
                "PropagateAtLaunch": False,
            }
            for tag in tags
        ],
    }


def published_generation(aws: Aws, bucket: str, options: RunOptions) -> int:
    """The size's latest promoted generation in the bucket, also one that the state has and no
    host published yet."""
    found = []
    for prefix in (f"{options.size}/", f"training/state/{options.size}/models/"):
        given = ("--bucket", bucket, "--prefix", prefix, "--delimiter", "/")
        answer = call(aws, options.stack_region, "s3api", "list-objects-v2", *given)
        names = [each["Prefix"].split("/")[-2] for each in answer.get("CommonPrefixes", [])]
        found += [int(name) for name in names if name.isdecimal()]
    return max(found, default=0)


def _with_target(aws: Aws, bucket: str, options: RunOptions) -> RunOptions:
    """The options with a target generation in the loop arguments: the hosts of a run each count
    their own promotions, so they share the generation that the run ends at instead."""
    given = host_loop_options(options.loop_args)
    if given.until_generation is not None:
        return options
    target = published_generation(aws, bucket, options) + given.promotions
    return replace(options, loop_args=loop.until_generation(options.loop_args, target))


def start_group(
    options: RunOptions, aws: Aws, now: datetime, plan: Plan, out: Writer = _stdout
) -> str:
    """Start the run as an Auto Scaling group of at most one host, which starts a new one for a
    host that is reclaimed, in any zone of the offers, and return the group's name.

    The group gets the offers of the first region and GPU of the plan (`fleet_groups`). The run
    is recorded in the ledger first, at the group's highest max price for all its hours: the
    hosts share one deadline, and the time without a host counts towards it. The group is empty
    until a schedule deletes it `TERMINATE_GRACE` after the deadline and an action of its own
    takes it to 0 hosts at the deadline, so that no host runs without an end. A launch that
    fails before that deletes what it created.
    """
    options = _with_target(aws, plan.bucket, options)
    name = group_name(host_run_id(now, options.size, options.commit))
    run = _run(options, now, plan, name)
    offers = [(offer, reserve(offer, options)) for offer in fleet_groups(plan.offers)[0]]
    first, region = offers[0][0], offers[0][0].region
    tags = _tags(options, run.run_id)
    security_group = ensure_security_group(aws, region, first.vpc, tags)
    dearest, highest = max(offers, key=lambda each: each[1].usd)
    # AWS chooses the type and zone of each host
    of_group = {
        "group": name,
        "relaunches": options.relaunches,
        "instance_type": None,
        "availability_zone": None,
    }
    entry = {**_ledger_entry(run, dearest, highest, options), **of_group}
    _reserve_in_ledger(aws, plan, entry, highest)
    template = None
    try:
        data = launch_template_data(first, options, security_group, tags, run.script)
        template = create_launch_template(aws, region, run.run_id, data, tags)
        request = json.dumps(group_request(offers, template, name, tags))
        _scaling(aws, region, "create-auto-scaling-group", "--cli-input-json", request)
        _set_ends(options, aws, (plan, run), region, name)
        _scaling(aws, region, "set-desired-capacity", *_named(name), *("--desired-capacity", "1"))
    except BaseException as error:
        try:
            delete_group(aws, region, name)
        except CloudError as left:
            by_hand = f"delete the group {name} in {region} by hand"
            raise CloudError(f"the launch failed ({error}): {by_hand}: {left}") from error
        if template is not None:
            delete_launch_template(aws, region, template)
        _settle_at_zero(aws, plan, run)
        raise
    # ponytail: the template stays, since the group needs it for every host. It costs nothing,
    # and a region has room for 5,000: delete those of ended runs once that gets close
    for line in group_text(name, region, plan.bucket, run, options.relaunches + 1):
        out(line)
    return name


def _scaling(aws: Aws, region: str, operation: str, *args: str) -> Any:
    return call(aws, region, "autoscaling", operation, *args)


def _named(name: str) -> tuple[str, str]:
    return ("--auto-scaling-group-name", name)


def _set_ends(
    options: RunOptions, aws: Aws, launch: tuple[Plan, Run], region: str, name: str
) -> None:
    """The ends of a group, whatever its hosts do: 0 hosts from the deadline on, and its
    deletion after it. Balancing the zones, which would replace a running host, is off."""
    plan, run = launch
    _scaling(aws, region, "suspend-processes", *_named(name), "--scaling-processes", "AZRebalance")
    deletion = {"AutoScalingGroupName": name, "ForceDelete": True}
    _schedule_after_deadline(options, aws, (plan, run), region, (DELETE_GROUP_TARGET, deletion))
    at = datetime.fromtimestamp(run.deadline, UTC).strftime(loop.LOG_TIME)
    _scaling(
        aws,
        region,
        "put-scheduled-update-group-action",
        *_named(name),
        *("--scheduled-action-name", "deadline", "--start-time", at),
        *("--min-size", "0", "--max-size", "0", "--desired-capacity", "0"),
    )


def delete_group(aws: Aws, region: str, name: str) -> None:
    """Delete a group and terminate its host; one that is not there is no error."""
    try:
        _scaling(aws, region, "delete-auto-scaling-group", *_named(name), "--force-delete")
    except CloudError as error:
        if "not found" not in str(error):
            raise


def started_hosts(aws: Aws, region: str, name: str) -> int:
    """How many hosts AWS started for a group, also a deleted one (AWS keeps that for 6 weeks)."""
    given = (*_named(name), "--include-deleted-groups")
    answer = _scaling(aws, region, "describe-scaling-activities", *given)
    return sum(
        activity["Description"].startswith("Launching a new EC2 instance")
        and activity["StatusCode"] not in ("Failed", "Cancelled")
        for activity in answer.get("Activities", [])
    )


def active_groups(aws: Aws, region: str) -> list[Host]:
    """The groups of `region` that start a host as soon as AWS has one, each as the host that it
    waits for or has; an AWS error is not a 'none'."""
    try:
        answer = _scaling(
            aws,
            region,
            "describe-auto-scaling-groups",
            *("--filters", f"Name=tag-key,Values={RUN_TAG}"),
        )
    except CloudError as error:
        raise CloudError(f"cannot check for a training group in {region}: {error}") from error
    found = []
    for group in answer.get("AutoScalingGroups", []):
        # a group being deleted has a status; one whose run ended wants no host
        if group.get("DesiredCapacity", 0) > 0 and not group.get("Status"):
            tags = {tag["Key"]: tag["Value"] for tag in group.get("Tags", [])}
            name = group["AutoScalingGroupName"]
            found.append(Host(region, name, "Auto Scaling group", "waiting", tags[RUN_TAG]))
    return found


def _launch_group(
    options: RunOptions,
    aws: Aws,
    plan: Plan,
    run: Run,
    attempt: tuple[int, Sequence[tuple[Offer, Reservation]]],
) -> tuple[Offer, str, dict[str, Any] | None]:
    """Record the reservation of a group of offers, the highest of them, launch one host on
    any of them with a fleet request and return the offer AWS chose, the instance id and, for a
    group of more than one offer, the chosen offer's ledger entry, which `start_host` puts in
    place of the group's once the host has its termination schedule."""
    index, group = attempt
    first, region = group[0][0], group[0][0].region
    tags = _tags(options, run.run_id)
    try:
        security_group = ensure_security_group(aws, region, first.vpc, tags)
    except CloudError as error:
        raise LaunchFailed(f"no security group: {error}") from error
    highest = max((reservation for _, reservation in group), key=lambda each: each.usd)
    entry = _ledger_entry(run, first, highest, options)
    _reserve_in_ledger(aws, plan, entry, highest)
    token = f"{run.run_id}-{index}"
    data = launch_template_data(first, options, security_group, tags, run.script)
    try:
        template = create_launch_template(aws, region, token, data, tags)
    except CloudError as error:
        _release(aws, plan, region, run, error)
    try:
        request = fleet_request(group, template, token)
        answer = call(aws, region, "ec2", "create-fleet", "--cli-input-json", json.dumps(request))
    except CloudError as error:
        _release(aws, plan, region, run, error)
    finally:
        delete_launch_template(aws, region, template)
    instance_ids = [i for host in answer.get("Instances", []) for i in host.get("InstanceIds", [])]
    if not instance_ids:
        _release(
            aws, plan, region, run, CloudError(f"aws ec2 create-fleet: {fleet_errors(answer)}")
        )
    chosen = answer["Instances"][0].get("LaunchTemplateAndOverrides", {}).get("Overrides", {})
    picked = (chosen.get("InstanceType"), chosen.get("SubnetId"))
    offer, reservation = next(
        ((o, r) for o, r in group if (o.spec.name, o.subnet) == picked), group[0]
    )
    chosen_entry = _ledger_entry(run, offer, reservation, options) if len(group) > 1 else None
    return offer, str(instance_ids[0]), chosen_entry


def create_launch_template(
    aws: Aws, region: str, token: str, data: dict[str, Any], tags: list[dict[str, str]]
) -> str:
    """Create the launch template of one fleet request and return its id."""
    request = {
        "ClientToken": token,
        "LaunchTemplateName": f"{TEMPLATE_PREFIX}-{token}",
        "LaunchTemplateData": data,
        "TagSpecifications": [{"ResourceType": "launch-template", "Tags": tags}],
    }
    answer = call(
        aws, region, "ec2", "create-launch-template", "--cli-input-json", json.dumps(request)
    )
    return str(answer["LaunchTemplate"]["LaunchTemplateId"])


def delete_launch_template(aws: Aws, region: str, template: str) -> None:
    """Delete a fleet request's launch template; the host it launched keeps running."""
    # ponytail: a template left over costs nothing and is named after its run, so a failed
    # delete is not worth failing the launch for
    with contextlib.suppress(CloudError):
        call(aws, region, "ec2", "delete-launch-template", "--launch-template-id", template)


def fleet_errors(answer: dict[str, Any]) -> str:
    """Why an instant fleet request launched no host, one reason per offer that AWS gave."""
    reasons = {
        f"{error.get('ErrorCode')}: {error.get('ErrorMessage')}"
        for error in answer.get("Errors", [])
    }
    return "; ".join(sorted(reasons)) or "no host and no error"


def _record_chosen(aws: Aws, plan: Plan, run: Run, chosen: dict[str, Any]) -> None:
    """Replace the reservation of a group of offers by that of the offer AWS chose: the group's
    is settled at 0 and the chosen offer's appended, in one write. The chosen reservation is at
    most the group's, so the limits still hold."""
    line = json.dumps(chosen)

    def change(ledger: str) -> str | None:
        if line in ledger.splitlines():
            return None
        released = _appended(ledger, settlement(run.run_id, 0, run.now))
        return _appended(released, chosen)

    rewrite(aws, plan.bucket, plan.bucket_region, plan.ledger_key, change)


def _reserve_in_ledger(
    aws: Aws, plan: Plan, entry: dict[str, Any], reservation: Reservation
) -> None:
    """Append the entry of a launch attempt to the ledger, checked against the limits on the
    ledger it is appended to: a refusal moves on to the next offer. An entry the ledger has
    already, from a write that S3 applied before it answered with a failed condition (a retry of
    the AWS CLI), is not appended again."""
    line = json.dumps(entry)

    def change(ledger: str) -> str | None:
        if line in ledger.splitlines():
            return None
        try:
            check_limits(reservation, plan.limits, month_cost(ledger).usd)
        except CloudError as refusal:
            raise LaunchFailed(str(refusal)) from refusal
        return _appended(ledger, entry)

    rewrite(aws, plan.bucket, plan.bucket_region, plan.ledger_key, change)


def _settle_at_zero(aws: Aws, plan: Plan, run: Run) -> None:
    """Settle the entry of a launch attempt that left no host running at 0 USD."""
    zero = settlement(run.run_id, 0, run.now)
    settle(aws, plan.bucket, plan.bucket_region, plan.ledger_key, zero)


def _release(aws: Aws, plan: Plan, region: str, run: Run, error: CloudError) -> NoReturn:
    """Settle the run's ledger entry at 0 USD after a failed launch; a host that carries the run
    id all the same, with no termination schedule, is terminated at once and keeps the
    reservation."""
    started = [host for host in active_hosts(aws, region) if host.run_id == run.run_id]
    if started:
        cause = f"the launch failed ({error}), but {started[0].describe()}"
        terminate_now(aws, region, started[0].instance_id, cause)
        kept = "it was terminated, and the ledger keeps the reservation"
        raise CloudError(f"{cause}: {kept}") from error
    _settle_at_zero(aws, plan, run)
    raise LaunchFailed(str(error)) from error


def terminate_now(aws: Aws, region: str, instance_id: str, cause: str) -> None:
    """Terminate a host that has no termination schedule, or fail with what to do by hand."""
    try:
        call(aws, region, "ec2", "terminate-instances", "--instance-ids", instance_id)
    except CloudError as error:
        by_hand = f"{instance_id} in {region} could not be terminated, terminate it by hand"
        raise CloudError(f"{cause}, and {by_hand}: {error}") from error


def _schedule_or_terminate(
    options: RunOptions,
    aws: Aws,
    launch: tuple[Plan, Run],
    region: str,
    instance_id: str,
    out: Writer,
) -> None:
    """The termination schedule of a launched host. Without it the host is terminated: if the
    schedule fails, its reservation is settled at 0 USD and the next offer is tried; if anything
    else ends the launcher here, Ctrl-C included, the exception goes on after the termination."""
    plan, run = launch
    try:
        schedule_termination(options, aws, plan, run, region, instance_id, out)
    except CloudError as error:
        terminate_now(aws, region, instance_id, f"no termination schedule ({error})")
        _settle_at_zero(aws, plan, run)
        terminated = f"so {instance_id} was terminated"
        failure = f"no termination schedule could be created, {terminated}: {error}"
        raise LaunchFailed(failure) from error
    except BaseException:
        terminate_now(aws, region, instance_id, "stopped before the termination schedule")
        raise


def schedule_termination(
    options: RunOptions,
    aws: Aws,
    plan: Plan,
    run: Run,
    region: str,
    instance_id: str,
    out: Writer = _stdout,
) -> None:
    """A one-time schedule in `region` that terminates the host `TERMINATE_GRACE` after its
    deadline."""
    target = (TERMINATE_TARGET, {"InstanceIds": [instance_id]})
    at = _schedule_after_deadline(options, aws, (plan, run), region, target)
    out(f"{PROGRAM}: {instance_id} is terminated at {at:%Y-%m-%d %H:%M} UTC at the latest")


def _schedule_after_deadline(
    options: RunOptions,
    aws: Aws,
    launch: tuple[Plan, Run],
    region: str,
    action: tuple[str, dict[str, Any]],
) -> datetime:
    """A one-time schedule in `region` that calls the AWS API of `action` with its input
    `TERMINATE_GRACE` after the run's deadline and then deletes itself; returns that time."""
    plan, run = launch
    arn, given = action
    at = datetime.fromtimestamp(run.deadline, UTC) + TERMINATE_GRACE
    role = f"arn:aws:iam::{plan.account}:role/{options.terminate_role}"
    target = {"Arn": arn, "RoleArn": role, "Input": json.dumps(given)}
    schedule = (
        *("--name", f"go3d-training-{run.run_id}", "--action-after-completion", "DELETE"),
        *("--schedule-expression", f"at({at:%Y-%m-%dT%H:%M:%S})"),
        *("--schedule-expression-timezone", "UTC", "--flexible-time-window", '{"Mode": "OFF"}'),
        *("--target", json.dumps(target)),
    )
    call(aws, region, "scheduler", "create-schedule", *schedule)
    return at


def launch(options: RunOptions, aws: Aws, clock: Clock, out: Writer = _stdout) -> str | None:
    """Launch the run and return its instance id or group; None for a dry run."""
    now = clock()
    plan = plan_run(options, aws, now, out)
    if options.dry_run:
        out(f"{PROGRAM}: dry run, nothing written or launched")
        return None
    return start(options, aws, now, plan, out)


def _ledger_entry(
    run: Run, offer: Offer, reservation: Reservation, options: RunOptions
) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "launched_at": run.now.strftime(loop.LOG_TIME),
        "region": offer.region,
        "availability_zone": offer.zone,
        "instance_type": offer.spec.name,
        # what the launch was told to take, which its relaunches take too
        "host_choice": options.instance_type,
        "spot_price_usd": offer.price,
        "max_price_usd": reservation.max_price,
        "overhead_usd_per_hour": round(reservation.overhead, 6),
        "hours": reservation.hours,
        "reserved_usd": round(reservation.usd, 4),
        "commit": options.commit,
        "loop_args": list(options.loop_args),
    }


def excluded_by_errors(surveys: Iterable[Survey]) -> list[str]:
    """The regions that an AWS error excluded, in order."""
    return sorted(survey.region for survey in surveys if survey.errors)


def offers_text(offers: Sequence[Offer], surveys: Iterable[Survey]) -> list[str]:
    """The lines on the cheapest offers and on the regions that AWS errors excluded."""
    top = offers[:LAUNCH_OFFERS]
    lines = [f"{PROGRAM}: the {len(top)} cheapest offers, by the cost of a game:"]
    lines += [f"  {offer.region:<16}{offer.describe()}" for offer in top]
    failed = excluded_by_errors(surveys)
    if failed:
        regions = ", ".join(failed)
        lines.append(f"{PROGRAM}: {len(failed)} regions excluded by AWS errors: {regions}")
    return lines


def launched_text(launched: str, region: str, bucket: str, run: Run) -> list[str]:
    """The lines on a launched host: its run, its deadline, and how to read its log."""
    return [
        *_started_text(launched, region, bucket, run),
        f"{PROGRAM}: shell: aws ssm start-session --target {launched} --region {region}",
    ]


def group_text(name: str, region: str, bucket: str, run: Run, hosts: int) -> list[str]:
    """The lines on a launched group: as on a host, and how to end it by hand."""
    delete = f"aws autoscaling delete-auto-scaling-group --auto-scaling-group-name {name}"
    return [
        *_started_text(f"the group {name}", region, bucket, run),
        f"{PROGRAM}: it starts up to {hosts} hosts, one at a time, until the run ends",
        f"{PROGRAM}: to end it by hand: {delete} --force-delete --region {region}",
    ]


def _started_text(launched: str, region: str, bucket: str, run: Run) -> list[str]:
    ends = datetime.fromtimestamp(run.deadline, UTC).strftime("%Y-%m-%d %H:%M UTC")
    log = f"s3://{bucket}/{log_key(run.run_id)}"
    return [
        f"{PROGRAM}: launched {launched} in {region}, run {run.run_id}, deadline {ends}",
        f"{PROGRAM}: log: aws s3 cp {log} -",
    ]


def log_key(run_id: str) -> str:
    """The key of the host log of a run in the model bucket."""
    return f"{LOG_PREFIX}/{run_id}.log"


def stop_marker_key(run_id: str) -> str:
    """The key whose object asks the host of a run to stop (cloud_bootstrap.sh)."""
    return f"{CONTROL_PREFIX}/{run_id}/{STOP_MARKER}"


def state_key(run_id: str) -> str:
    """The key of what the dashboards keep of a run: its relaunches, tries and stop request."""
    return f"{CONTROL_PREFIX}/{run_id}/{STATE_FILE}"


def queue_key() -> str:
    """The key of the launches that wait for their size's host to end (`sources.LaunchQueue`)."""
    return f"{CONTROL_PREFIX}/{QUEUE_FILE}"


def relaunch_claim_key(run_id: str) -> str:
    """The key whose object claims the relaunch of a run for one dashboard."""
    return f"{CONTROL_PREFIX}/{run_id}/{RELAUNCH_CLAIM}"


@dataclass(frozen=True)
class Claim:
    """The claim of a run's relaunch: the dashboard that holds it, and when it last tried the
    relaunch (None in an object that is no dashboard's claim)."""

    dashboard: str
    tried_at: datetime | None

    def stale(self, now: datetime, stale_after: timedelta) -> bool:
        """Whether its holder did not try for longer than `stale_after`: it is gone."""
        return self.tried_at is None or now - self.tried_at > stale_after

    def text(self) -> str:
        tried_at = None if self.tried_at is None else self.tried_at.strftime(loop.LOG_TIME)
        return json.dumps({"dashboard": self.dashboard, "tried_at": tried_at}) + "\n"


def read_claim(text: str) -> Claim | None:
    """The claim in the text of a claim object, None if it is empty."""
    if not text.strip():
        return None
    try:
        values = json.loads(text)
        tried_at = datetime.strptime(values["tried_at"], loop.LOG_TIME).replace(tzinfo=UTC)
        return Claim(str(values["dashboard"]), tried_at)
    except (ValueError, KeyError, TypeError):
        return Claim(text.strip(), None)


def claim_relaunch(
    aws: Aws,
    bucket: str,
    region: str,
    run_id: str,
    owner: str,
    now: datetime,
    stale_after: timedelta,
) -> Claim:
    """Claim the relaunch of a run for the dashboard `owner` as it tries it at `now`, and return
    the claim that holds it: a dashboard relaunches a run only if that is its own, so two
    dashboards on one bucket relaunch it once. The claim is created if there is none, refreshed
    if it is `owner`'s, and taken over if its holder did not refresh it for longer than
    `stale_after`; any other claim is a live dashboard's and stays. Every write is conditional
    on the claim it replaces, so two dashboards that take over one claim at once leave one."""
    mine = Claim(owner, now)

    def change(text: str) -> str | None:
        held = read_claim(text)
        if held is None or held.dashboard == owner or held.stale(now, stale_after):
            return mine.text()
        return None

    written = rewrite(aws, bucket, region, relaunch_claim_key(run_id), change)
    held = read_claim(written.text) if written.etag is None else None
    return held or mine


def end_waiting_run(
    aws: Aws, bucket: str, stack_region: str, group: Host, now: datetime
) -> Rewritten:
    """End a run whose group waits for a host: delete the group, and end the run's log, which
    no host does then, as a host would, so that the run shows as stopped and its size is free."""
    delete_group(aws, group.region, group.instance_id)
    end = f"{now:{loop.LOG_TIME}} go3d-training: stopped: by the dashboard, while no host ran\n"
    return rewrite(aws, bucket, stack_region, log_key(group.run_id), lambda log: f"{log}{end}")


def request_stop(aws: Aws, bucket: str, region: str, run_id: str, now: datetime) -> None:
    """Write the stop marker of a run; its host stops the loop within a minute."""
    uri = f"s3://{bucket}/{stop_marker_key(run_id)}"
    aws(["s3", "cp", "-", uri, "--region", region], f"stop requested at {now:%Y-%m-%dT%H:%M:%SZ}\n")


def _commit(text: str) -> str:
    if not COMMIT.fullmatch(text):
        raise argparse.ArgumentTypeError(f"{text} is not a commit hash (7 to 40 hex digits)")
    return text


def _positive_float(text: str) -> float:
    value = float(text)
    if not 0 < value < math.inf:
        raise argparse.ArgumentTypeError(f"{text} is not more than 0")
    return value


def _spot_bid(text: str) -> float:
    try:
        bid = spot_bid(float(text))
    except ValueError:
        bid = None
    if bid is None:
        raise argparse.ArgumentTypeError(f"{text}: {BID_REFUSAL}")
    return bid


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        usage=f"{PROGRAM} --commit SHA --hours H [options] -- <promotion-loop arguments>",
        description="Run promotion-loop once on the cheapest usable GPU spot host, under the "
        "cost limits of the Terraform stack. The host adds --bucket <model bucket>.",
    )
    parser.add_argument("--commit", type=_commit, required=True, help="the commit to run")
    parser.add_argument(
        "--hours", type=_positive_float, required=True, help="the deadline of the host"
    )
    parser.add_argument("--environment", choices=ENVIRONMENTS, default=DEFAULT_ENVIRONMENT)
    parser.add_argument("--stack-region", default=DEFAULT_STACK_REGION)
    parser.add_argument("--repository", default=DEFAULT_REPOSITORY, help="the git URL to clone")
    parser.add_argument(
        "--price-factor",
        type=_positive_float,
        default=DEFAULT_PRICE_FACTOR,
        help="the spot max price over the current price",
    )
    parser.add_argument(
        "--max-price",
        type=_spot_bid,
        help="the spot bid in USD/h, instead of --price-factor: no dearer offer is tried",
    )
    parser.add_argument(
        "--instance-type",
        help="the only instance type or GPU, such as L4, to try (default: the cheapest usable one)",
    )
    parser.add_argument(
        "--relaunches",
        type=int,
        choices=range(MAX_RELAUNCHES + 1),
        default=0,
        metavar=f"0..{MAX_RELAUNCHES}",
        help="the hosts that AWS may start after the first one, each for one that it reclaimed, "
        "within the --hours, which go on while none runs (default: 0)",
    )
    parser.add_argument("--profile", help="the AWS CLI profile (default: the default chain)")
    parser.add_argument(
        "--dry-run", action="store_true", help="choose and check, but write and launch nothing"
    )
    return parser


def parse_options(argv: Sequence[str]) -> RunOptions:
    """The options before `--`, and the loop arguments after it, checked by the loop's parser."""
    separator = list(argv).index("--") if "--" in argv else len(argv)
    parser = _parser()
    args = parser.parse_args(argv[:separator])
    loop_args = tuple(argv[separator + 1 :])
    if args.price_factor < 1:
        parser.error("--price-factor must be 1 or more: below the price, no host starts")
    loop_options = loop.LoopOptions(**vars(loop.option_parser().parse_args(loop_args)))
    problem = host_loop_problem(loop_options)
    if problem is not None:
        parser.error(problem)
    return RunOptions(loop_args=loop_args, size=loop_options.size, **vars(args))


def host_loop_problem(options: loop.LoopOptions) -> str | None:
    """Why the loop options cannot run on a host, or None if they can."""
    if options.bucket is not None:
        return "the host adds --bucket to the loop arguments: leave it out"
    if options.log is not None:
        return "the host adds --log to the loop arguments: leave it out"
    return loop.invalid_options(options)


def host_loop_options(loop_args: Sequence[str]) -> loop.LoopOptions:
    """The loop options of a host run, or a CloudError naming what is wrong with them."""
    try:
        options = loop.parse_loop_options(loop_args)
    except loop.LoopError as error:
        raise CloudError(str(error)) from error
    problem = host_loop_problem(options)
    if problem is not None:
        raise CloudError(problem)
    return options


def _utc_now() -> datetime:
    return datetime.now(UTC)


def main(
    argv: Sequence[str] | None = None,
    aws_factory: Callable[[str | None], Aws] = aws_cli,
    clock: Clock = _utc_now,
) -> None:
    options = parse_options(sys.argv[1:] if argv is None else argv)
    try:
        launch(options, aws_factory(options.profile), clock)
    except CloudError as error:
        print(f"{PROGRAM}: error: {error}", file=sys.stderr)
        sys.exit(FAILURE_EXIT_CODE)
