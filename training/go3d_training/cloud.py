"""cloud-run: one `promotion-loop` run on the cheapest usable GPU spot host in the cloud.

Run from `training/` with the operator's AWS profile, e.g.
`cloud-run --commit <sha> --hours 9 -- --size 7 --promotions 1`. The launcher

- looks for a training host that still runs in any enabled region, and launches nothing if
  there is one;
- finds the cheapest current spot offer of a usable instance type over all enabled regions and
  their availability zones (x86_64, an NVIDIA GPU with 6 GiB or more, 4 vCPUs and 16 GiB or
  more, a family the Deep Learning Base GPU AMI supports, a default VPC and a spot G quota of at
  least the type's vCPUs), prints the top offers and its choice;
- reserves `--hours` times the spot max price, which it fixes at launch, plus the hourly rates
  of the root volume and the public IPv4 address, and refuses a run over the per-run limit or
  one that takes this month's reserved costs over the monthly limit. Both limits are SSM
  parameters of the Terraform stack; the month's reservations are a ledger in the model bucket,
  `training/ledger/<yyyy-mm>.jsonl`, written before the launch and released if it fails, when
  the next offers are tried;
- starts one host whose user data (`cloud_bootstrap.sh`) arms the deadline first, then clones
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
import json
import math
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib.resources import files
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

SECURITY_GROUP = "go3d-training"
# the tag that marks a training host, whatever the environment; its value is the run id
RUN_TAG = "go3d-training-run"
ACTIVE_STATES = ("pending", "running", "shutting-down", "stopping", "stopped")
LEDGER_PREFIX = "training/ledger"
LOG_PREFIX = "training/logs"
# training/control/<run id>/stop: a host that sees it stops its loop as on a spot interruption
CONTROL_PREFIX = "training/control"
STOP_MARKER = "stop"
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
    subnet: str
    vpc: str
    spec: InstanceSpec
    price: float
    image_id: str
    root_device: str

    def describe(self) -> str:
        spec = self.spec
        hardware = f"{spec.vcpus} vCPUs, {spec.memory_mib // 1024} GiB, {spec.gpu}"
        gpu = f"{spec.gpu_mib // 1024} GiB"
        return f"{spec.name} in {self.zone} ({hardware} {gpu}) at {self.price:.4f} USD/h"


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
        Offer(region, zone, subnets[zone], vpc, specs[name], price, image_id, root_device)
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


def _default_subnets(aws: Aws, region: str, vpc: str) -> dict[str, str]:
    """The default subnet of each availability zone of the default VPC `vpc`."""
    filters = (f"Name=vpc-id,Values={vpc}", "Name=default-for-az,Values=true")
    subnets = call(aws, region, "ec2", "describe-subnets", "--filters", *filters)
    return {subnet["AvailabilityZone"]: subnet["SubnetId"] for subnet in subnets["Subnets"]}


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


def ranked(surveys: Iterable[Survey]) -> list[Offer]:
    """All offers, the cheapest first; ties go by region, zone and type, for a stable choice."""
    offers = [offer for survey in surveys for offer in survey.offers]
    return sorted(offers, key=lambda o: (o.price, o.region, o.zone, o.spec.name))


def max_price(price: float, factor: float) -> float:
    """The spot max price for the current `price`, rounded up to a hundredth of a cent."""
    return math.ceil(round(price * factor * 10_000, 6)) / 10_000


def check_limits(reservation: Reservation, limits: Limits, month_reserved: float) -> None:
    """Refuse a run over the per-run limit, or one that takes the month over its limit."""
    if reservation.usd > limits.run_usd:
        run_limit = f"the per-run limit of {limits.run_usd:.2f} USD"
        raise CloudError(f"the run reserves {reservation.describe()}, over {run_limit}")
    month = month_reserved + reservation.usd
    if month > limits.month_usd:
        sums = f"{month_reserved:.2f} USD reserved this month plus {reservation.usd:.2f} USD"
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


def account_id(aws: Aws, options: RunOptions) -> str:
    return str(call(aws, options.stack_region, "sts", "get-caller-identity")["Account"])


def model_bucket(account: str, options: RunOptions) -> str:
    """The stack's model bucket, named as `local.model_bucket_name` names it."""
    return f"go3d-models-{account}-{options.stack_region}{options.suffix}"


def _exists(aws: Aws, bucket: str, region: str, key: str) -> bool:
    listing = call(aws, region, "s3api", "list-objects-v2", "--bucket", bucket, "--prefix", key)
    return key in [entry["Key"] for entry in listing.get("Contents", [])]


def check_generation_zero(aws: Aws, bucket: str, options: RunOptions) -> None:
    """Refuse a run whose size has no generation 0 in the bucket for the host to pull."""
    key = f"{options.size}/0/{MODEL_FILE_NAME}"
    if not _exists(aws, bucket, options.stack_region, key):
        publish = "publish the size's generations first (PublishModels)"
        raise CloudError(f"no generation 0 at s3://{bucket}/{key}: {publish}")


def ledger_key(now: datetime) -> str:
    return f"{LEDGER_PREFIX}/{now:%Y-%m}.jsonl"


def read_ledger(aws: Aws, bucket: str, region: str, key: str) -> str:
    """The ledger at `key`, empty if the month has none yet."""
    if not _exists(aws, bucket, region, key):
        return ""
    return aws(["s3", "cp", f"s3://{bucket}/{key}", "-", "--region", region], None)


def reserved_in(ledger: str) -> float:
    """The sum of the reservations of a ledger; a line that is not an entry fails."""
    try:
        return sum(float(json.loads(line)["reserved_usd"]) for line in ledger.splitlines() if line)
    except (ValueError, KeyError, TypeError) as error:
        raise CloudError(f"the ledger has a line that is not an entry: {error}") from error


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


def user_data(settings: HostSettings, loop_args: Sequence[str]) -> str:
    """The bootstrap script with the settings and the loop arguments in front of it."""
    script = files("go3d_training").joinpath(BOOTSTRAP).read_text()
    body = script.split("\n", 1)[1] if script.startswith("#!") else script
    values = {
        "BUCKET": settings.bucket,
        "BUCKET_REGION": settings.bucket_region,
        "RUN_ID": settings.run_id,
        "COMMIT": settings.commit,
        "REPOSITORY": settings.repository,
        "DEADLINE": str(settings.deadline),
        "SIZE": str(settings.size),
    }
    assignments = [f"{name}={shlex.quote(value)}" for name, value in values.items()]
    header = ["#!/bin/bash", f"# settings of run {settings.run_id}, written by {PROGRAM}"]
    text = "\n".join([*header, *assignments, f"set -- {shlex.join(loop_args)}", body])
    if len(text.encode()) > USER_DATA_LIMIT:
        raise CloudError(f"the user data has more than the {USER_DATA_LIMIT} bytes EC2 accepts")
    return text


def run_instances_request(
    offer: Offer,
    reservation: Reservation,
    options: RunOptions,
    launch: tuple[str, str],
    tags: list[dict[str, str]],
    script: str,
) -> dict[str, Any]:
    """The request of the spot host: no SSH key, terminated by its own power-off. `launch` is
    the security group and the client token, with which a retry of the same attempt launches
    no second host."""
    group, token = launch
    spot = {
        "MaxPrice": f"{reservation.max_price:.4f}",
        "SpotInstanceType": "one-time",
        "InstanceInterruptionBehavior": "terminate",
    }
    volume = {
        "DeleteOnTermination": True,
        "VolumeSize": ROOT_VOLUME_GIB,
        "VolumeType": "gp3",
        "Encrypted": True,
    }
    return {
        "ImageId": offer.image_id,
        "InstanceType": offer.spec.name,
        "MinCount": 1,
        "MaxCount": 1,
        "ClientToken": token,
        "SubnetId": offer.subnet,
        "SecurityGroupIds": [group],
        "IamInstanceProfile": {"Name": options.training_name},
        "InstanceInitiatedShutdownBehavior": "terminate",
        "InstanceMarketOptions": {"MarketType": "spot", "SpotOptions": spot},
        "BlockDeviceMappings": [{"DeviceName": offer.root_device, "Ebs": volume}],
        "MetadataOptions": {"HttpTokens": "required"},
        "TagSpecifications": [
            {"ResourceType": kind, "Tags": tags} for kind in ("instance", "volume")
        ],
        # the CLI encodes it in base64, as the EC2 API wants
        "UserData": script,
    }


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
    """The offers to try, the cheapest first, and what their reservations are checked against."""

    account: str
    bucket: str
    bucket_region: str
    offers: tuple[Offer, ...]
    limits: Limits
    ledger_key: str
    ledger: str


@dataclass(frozen=True)
class Run:
    """What every launch attempt of a run shares."""

    run_id: str
    now: datetime
    deadline: int
    script: str


def reserve(offer: Offer, options: RunOptions) -> Reservation:
    """The reservation of `offer` up to its termination by the schedule, after the deadline."""
    hours = options.hours + TERMINATE_GRACE / timedelta(hours=1)
    return Reservation(hours, max_price(offer.price, options.price_factor))


def survey(aws: Aws, regions: Sequence[str], now: datetime) -> list[Survey]:
    """The surveys of `regions`, made at the same time."""
    with ThreadPoolExecutor(max_workers=max(len(regions), 1)) as pool:
        return list(pool.map(lambda r: survey_region(aws, r, now), regions))


def plan_run(options: RunOptions, aws: Aws, now: datetime, out: Writer = _stdout) -> Plan:
    """The usable offers, if no training host runs and the limits allow the cheapest one."""
    account = account_id(aws, options)
    bucket = model_bucket(account, options)
    limits = read_limits(aws, options)
    check_generation_zero(aws, bucket, options)
    regions = enabled_regions(aws, options)
    with ThreadPoolExecutor(max_workers=max(len(regions), 1)) as pool:
        hosts = [
            host for found in pool.map(lambda r: active_hosts(aws, r), regions) for host in found
        ]
    if hosts:
        raise CloudError("; ".join(host.describe() for host in hosts))
    surveys = survey(aws, regions, now)
    offers = ranked(surveys)
    if not offers:
        excluded = sorted({reason for survey in surveys for reason in survey.exclusions})
        raise CloudError("no usable spot offer; excluded:\n  " + "\n  ".join(excluded))
    for line in offers_text(offers, surveys):
        out(line)
    key = ledger_key(now)
    ledger = read_ledger(aws, bucket, options.stack_region, key)
    month_reserved = reserved_in(ledger)
    reservation = reserve(offers[0], options)
    check_limits(reservation, limits, month_reserved)
    month = f"{month_reserved + reservation.usd:.2f} of {limits.month_usd:.2f} USD this month"
    out(f"{PROGRAM}: choice: {offers[0].describe()} in {offers[0].region}")
    out(f"{PROGRAM}: reserves {reservation.describe()}, {month}")
    top = tuple(offers[:TOP_OFFERS])
    return Plan(account, bucket, options.stack_region, top, limits, key, ledger)


def host_run_id(now: datetime, size: int, commit: str) -> str:
    """The run id of a host launched at `now` for `size` from `commit`."""
    return loop.run_id(now, size, commit[:7])


def start_host(
    options: RunOptions, aws: Aws, now: datetime, plan: Plan, out: Writer = _stdout
) -> str:
    """Launch the host on the first offer that starts and return its instance id.

    Each offer is checked against the limits again and recorded in the ledger before its launch;
    a launch that fails with no host started releases its entry, and the next offer is tried.
    """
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
    )
    script = user_data(settings, [*options.loop_args, "--bucket", plan.bucket])
    run = Run(run_id, now, deadline, script)
    attempts = []
    for index, offer in enumerate(plan.offers):
        reservation = reserve(offer, options)
        try:
            _within_limits(reservation, plan)
            instance_id = _launch_offer(options, aws, plan, run, (index, offer), reservation)
            _schedule_or_terminate(options, aws, (plan, run), offer.region, instance_id, out)
        except LaunchFailed as failure:
            attempts.append(f"{offer.describe()} in {offer.region}: {failure}")
            out(f"{PROGRAM}: launch failed: {attempts[-1]}")
            continue
        for line in launched_text(instance_id, offer.region, plan.bucket, run_id, deadline):
            out(line)
        return instance_id
    raise CloudError("every launch failed:\n  " + "\n  ".join(attempts))


def _within_limits(reservation: Reservation, plan: Plan) -> None:
    """The limit check of an offer after the first: a refusal moves on to the next offer."""
    try:
        check_limits(reservation, plan.limits, reserved_in(plan.ledger))
    except CloudError as refusal:
        raise LaunchFailed(str(refusal)) from refusal


def _launch_offer(
    options: RunOptions,
    aws: Aws,
    plan: Plan,
    run: Run,
    attempt: tuple[int, Offer],
    reservation: Reservation,
) -> str:
    """Record the reservation, launch the host of the offer and return its instance id."""
    index, offer = attempt
    tags = _tags(options, run.run_id)
    try:
        group = ensure_security_group(aws, offer.region, offer.vpc, tags)
    except CloudError as error:
        raise LaunchFailed(f"no security group: {error}") from error
    entry = json.dumps(_ledger_entry(run, offer, reservation, options))
    _write_ledger(aws, plan, f"{plan.ledger}{entry}\n")
    token = f"{run.run_id}-{index}"
    request = run_instances_request(offer, reservation, options, (group, token), tags, run.script)
    try:
        answer = call(
            aws, offer.region, "ec2", "run-instances", "--cli-input-json", json.dumps(request)
        )
    except CloudError as error:
        _release(aws, plan, offer.region, run.run_id, error)
    return str(answer["Instances"][0]["InstanceId"])


def _release(aws: Aws, plan: Plan, region: str, run_id: str, error: CloudError) -> NoReturn:
    """Remove the run's ledger entry after a failed launch; a host that carries the run id all
    the same, with no termination schedule, is terminated at once and keeps the reservation."""
    started = [host for host in active_hosts(aws, region) if host.run_id == run_id]
    if started:
        cause = f"the launch failed ({error}), but {started[0].describe()}"
        terminate_now(aws, region, started[0].instance_id, cause)
        kept = "it was terminated, and the ledger keeps the reservation"
        raise CloudError(f"{cause}: {kept}") from error
    _write_ledger(aws, plan, plan.ledger)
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
    schedule fails, its reservation is released and the next offer is tried; if anything else
    ends the launcher here, Ctrl-C included, the exception goes on after the termination."""
    plan, run = launch
    try:
        schedule_termination(options, aws, plan, run, region, instance_id, out)
    except CloudError as error:
        terminate_now(aws, region, instance_id, f"no termination schedule ({error})")
        _write_ledger(aws, plan, plan.ledger)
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
    deadline and then deletes itself."""
    at = datetime.fromtimestamp(run.deadline, UTC) + TERMINATE_GRACE
    role = f"arn:aws:iam::{plan.account}:role/{options.terminate_role}"
    target = {
        "Arn": TERMINATE_TARGET,
        "RoleArn": role,
        "Input": json.dumps({"InstanceIds": [instance_id]}),
    }
    schedule = (
        *("--name", f"go3d-training-{run.run_id}", "--action-after-completion", "DELETE"),
        *("--schedule-expression", f"at({at:%Y-%m-%dT%H:%M:%S})"),
        *("--schedule-expression-timezone", "UTC", "--flexible-time-window", '{"Mode": "OFF"}'),
        *("--target", json.dumps(target)),
    )
    call(aws, region, "scheduler", "create-schedule", *schedule)
    out(f"{PROGRAM}: {instance_id} is terminated at {at:%Y-%m-%d %H:%M} UTC at the latest")


def launch(options: RunOptions, aws: Aws, clock: Clock, out: Writer = _stdout) -> str | None:
    """Launch the run's host and return its instance id; None for a dry run."""
    now = clock()
    plan = plan_run(options, aws, now, out)
    if options.dry_run:
        out(f"{PROGRAM}: dry run, nothing written or launched")
        return None
    return start_host(options, aws, now, plan, out)


def _ledger_entry(
    run: Run, offer: Offer, reservation: Reservation, options: RunOptions
) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "launched_at": run.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "region": offer.region,
        "availability_zone": offer.zone,
        "instance_type": offer.spec.name,
        "spot_price_usd": offer.price,
        "max_price_usd": reservation.max_price,
        "overhead_usd_per_hour": round(reservation.overhead, 6),
        "hours": reservation.hours,
        "reserved_usd": round(reservation.usd, 4),
        "commit": options.commit,
        "loop_args": list(options.loop_args),
    }


def _write_ledger(aws: Aws, plan: Plan, ledger: str) -> None:
    uri = f"s3://{plan.bucket}/{plan.ledger_key}"
    aws(["s3", "cp", "-", uri, "--region", plan.bucket_region], ledger)


def excluded_by_errors(surveys: Iterable[Survey]) -> list[str]:
    """The regions that an AWS error excluded, in order."""
    return sorted(survey.region for survey in surveys if survey.errors)


def offers_text(offers: Sequence[Offer], surveys: Iterable[Survey]) -> list[str]:
    """The lines on the cheapest offers and on the regions that AWS errors excluded."""
    lines = [f"{PROGRAM}: the {min(len(offers), TOP_OFFERS)} cheapest offers:"]
    lines += [f"  {offer.region:<16}{offer.describe()}" for offer in offers[:TOP_OFFERS]]
    failed = excluded_by_errors(surveys)
    if failed:
        regions = ", ".join(failed)
        lines.append(f"{PROGRAM}: {len(failed)} regions excluded by AWS errors: {regions}")
    return lines


def launched_text(
    instance_id: str, region: str, bucket: str, run_id: str, deadline: int
) -> list[str]:
    """The lines on a launched host: its run, its deadline, and how to read its log."""
    ends = datetime.fromtimestamp(deadline, UTC).strftime("%Y-%m-%d %H:%M UTC")
    log = f"s3://{bucket}/{log_key(run_id)}"
    return [
        f"{PROGRAM}: launched {instance_id} in {region}, run {run_id}, deadline {ends}",
        f"{PROGRAM}: log: aws s3 cp {log} -",
        f"{PROGRAM}: shell: aws ssm start-session --target {instance_id} --region {region}",
    ]


def log_key(run_id: str) -> str:
    """The key of the host log of a run in the model bucket."""
    return f"{LOG_PREFIX}/{run_id}.log"


def stop_marker_key(run_id: str) -> str:
    """The key whose object asks the host of a run to stop (cloud_bootstrap.sh)."""
    return f"{CONTROL_PREFIX}/{run_id}/{STOP_MARKER}"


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
