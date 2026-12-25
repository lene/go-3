import base64
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from go3d_training import cloud as cloud_module
from go3d_training import runs
from go3d_training.cloud import (
    ACTIVE_STATES,
    BID_REFUSAL,
    OVERHEAD_USD_PER_HOUR,
    RUN_TAG,
    TERMINATE_TARGET,
    Claim,
    CloudError,
    HostSettings,
    InstanceSpec,
    Limits,
    Offer,
    Reservation,
    Survey,
    aws_cli,
    check_limits,
    claim_relaunch,
    fleet_groups,
    host_loop_options,
    instance_spec,
    launch,
    main,
    max_price,
    month_cost,
    parse_options,
    placement_scores,
    plan_run,
    ranked,
    read_claim,
    read_limits,
    relaunch_claim_key,
    request_stop,
    reserve,
    spot_bid,
    stop_marker_key,
    survey_region,
    user_data,
    write_month_limit,
)
from go3d_training.loop import option_parser

NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
ACCOUNT = "123456789012"
BUCKET = f"go3d-models-{ACCOUNT}-eu-central-1"
LEDGER = f"s3://{BUCKET}/training/ledger/2026-12.jsonl"
COMMIT = "be4b25ed802f53f3eea454563710d0b0bb6a0efc"
RUN_LIMIT = "/go3d/training/run-limit-usd"
MONTH_LIMIT = "/go3d/training/month-limit-usd"
REGIONS = ("eu-central-1", "us-east-1", "us-west-2")
RUN_ID = "20261209T120000Z-7-be4b25e"
INSTANCE = "i-0123456789abcdef0"
# the root volume and the public IPv4 address, per hour
OVERHEAD = 100 * 0.08 / 730 + 0.005
# the hours of a run are reserved up to its termination schedule, 10 minutes after the deadline
GRACE_HOURS = 1 / 6


def zone_id(region: str, zone: str) -> str:
    """The id of zone `zone` ("a", "b", ...) of `region`, which is not its name."""
    return f"{region}-az{'abcdef'.index(zone) + 1}"


def generation_zero(bucket: str, size: int) -> str:
    return f"s3://{bucket}/{size}/0/model.onnx"


def gpu_type(
    name: str,
    vcpus: int = 4,
    memory_mib: int = 16384,
    gpu_mib: int = 22888,
    manufacturer: str = "NVIDIA",
    architecture: str = "x86_64",
    gpu: str = "L4",
) -> dict[str, Any]:
    """An instance type as describe-instance-types describes it."""
    gpus = [{"Name": gpu, "Manufacturer": manufacturer, "MemoryInfo": {"SizeInMiB": gpu_mib}}]
    return {
        "InstanceType": name,
        "VCpuInfo": {"DefaultVCpus": vcpus},
        "MemoryInfo": {"SizeInMiB": memory_mib},
        "ProcessorInfo": {"SupportedArchitectures": [architecture]},
        "GpuInfo": {"Gpus": gpus},
    }


TYPES = [
    gpu_type("g6.xlarge"),
    gpu_type("g4dn.xlarge", gpu_mib=16384, gpu="T4"),
    gpu_type("g6.12xlarge", vcpus=48, memory_mib=196608),
    gpu_type("g6f.large", vcpus=2, memory_mib=8192, gpu_mib=2861),
]


def etag(text: str) -> str:
    """The ETag of an object, quoted as S3 gives it."""
    return f'"{hashlib.sha256(text.encode()).hexdigest()[:32]}"'


# what S3 answers to a conditional write whose condition failed, or that raced another one
CONDITION_ERRORS = {
    "PreconditionFailed": "At least one of the pre-conditions you specified did not hold",
    "ConditionalRequestConflict": (
        "A conflicting conditional operation is currently in progress against this resource"
    ),
}


class FakeAws:
    """The AWS CLI of an account with three enabled regions, each with a default VPC, and a
    bucket whose objects have ETags and take conditional writes."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.objects: dict[str, str] = {generation_zero(BUCKET, 7): "model"}
        # run before the next conditional writes, as another writer between a read and a write
        self.before_put: list[Callable[[], None]] = []
        # the error code of a conditional write that finds the object changed
        self.condition_error = "PreconditionFailed"
        # the next writes that are applied but answered with a failed condition
        self.lost_answers = 0
        self.parameters = {RUN_LIMIT: "10", MONTH_LIMIT: "30"}
        self.default_vpc = dict.fromkeys(REGIONS, True)
        self.quota = dict.fromkeys(REGIONS, 16.0)
        self.hosts: dict[str, list[dict[str, Any]]] = {}
        self.groups: dict[str, str] = {}
        self.failing: set[tuple[str, str]] = set()
        # with a failed launch, the run id of the host left with the run's tag, if any
        self.host_after_failure: str | None = None
        # (operation, region) that raise another exception than a failed call
        self.raising: dict[tuple[str, str], BaseException] = {}
        # the zones with a default subnet; zone "c" of us-east-1 has none
        self.subnet_zones = {"eu-central-1": "abc", "us-east-1": "ab", "us-west-2": "abc"}
        # (type, zone, price); zone "c" of us-east-1 has no default subnet
        self.prices = {
            "eu-central-1": [("g6.xlarge", "a", "0.6500"), ("g4dn.xlarge", "b", "0.7000")],
            "us-east-1": [("g6.xlarge", "a", "0.5500"), ("g4dn.xlarge", "c", "0.2000")],
            "us-west-2": [("g4dn.xlarge", "a", "0.5600")],
        }
        # the spot placement score of each zone id; zones left out have none
        self.scores = {zone_id(r, z): 5 for r, zones in self.subnet_zones.items() for z in zones}
        # the launch templates by id; which override of a fleet request AWS launches; the
        # regions where a fleet request finds no capacity
        self.templates: dict[str, Any] = {}
        self.fleet_pick = 0
        self.no_capacity: set[str] = set()
        self.scaling_groups: dict[str, list[dict[str, Any]]] = {}
        # what the groups did, also the deleted ones, as (what, status)
        self.activities: list[tuple[str, str]] = []

    def __call__(self, args: Sequence[str], stdin: str | None = None) -> str:
        args = list(args)
        self.calls.append(args)
        if args[:2] == ["s3", "cp"]:
            return self._copy(args[2], args[3], stdin)
        region = args[args.index("--region") + 1]
        operation = args[1]
        if (operation, region) in self.raising:
            raise self.raising[operation, region]
        if (operation, region) in self.failing:
            if operation == "run-instances" and self.host_after_failure:
                self.hosts[region] = [launched_host("i-0half", self.host_after_failure)]
            raise CloudError(f"aws {operation}: AccessDenied in {region}")
        handler = getattr(self, operation.replace("-", "_"))
        return json.dumps(handler(region, args))

    def operations(self, name: str) -> list[list[str]]:
        return [call for call in self.calls if call[1] == name]

    def _copy(self, source: str, target: str, stdin: str | None) -> str:
        if source == "-":
            self.objects[target] = stdin or ""
            return ""
        return self.objects[source]

    def get_caller_identity(self, region: str, args: list[str]) -> Any:
        return {"Account": ACCOUNT}

    def get_parameters(self, region: str, args: list[str]) -> Any:
        names = args[args.index("--names") + 1 : args.index("--region")]
        found = [{"Name": n, "Value": self.parameters[n]} for n in names if n in self.parameters]
        return {"Parameters": found}

    def put_parameter(self, region: str, args: list[str]) -> Any:
        assert "--overwrite" in args
        self.parameters[args[args.index("--name") + 1]] = args[args.index("--value") + 1]
        return {"Version": 2, "Tier": "Standard"}

    def describe_regions(self, region: str, args: list[str]) -> Any:
        return {"Regions": [{"RegionName": name} for name in REGIONS]}

    def describe_instances(self, region: str, args: list[str]) -> Any:
        return {"Reservations": [{"Instances": self.hosts.get(region, [])}]}

    def describe_vpcs(self, region: str, args: list[str]) -> Any:
        return {"Vpcs": [{"VpcId": f"vpc-{region}"}] if self.default_vpc[region] else []}

    def get_service_quota(self, region: str, args: list[str]) -> Any:
        return {
            "Quota": {
                "QuotaName": "All G and VT Spot Instance Requests",
                "Value": self.quota[region],
            }
        }

    def describe_instance_types(self, region: str, args: list[str]) -> Any:
        return {"InstanceTypes": self.types}

    types = TYPES

    def describe_subnets(self, region: str, args: list[str]) -> Any:
        subnets = [
            {
                "AvailabilityZone": f"{region}{z}",
                "AvailabilityZoneId": zone_id(region, z),
                "SubnetId": f"subnet-{region}{z}",
            }
            for z in self.subnet_zones[region]
        ]
        return {"Subnets": subnets}

    def describe_spot_price_history(self, region: str, args: list[str]) -> Any:
        history = [
            {
                "InstanceType": name,
                "AvailabilityZone": f"{region}{zone}",
                "SpotPrice": price,
                "Timestamp": stamp[0] if stamp else "2026-12-09T08:00:00+00:00",
            }
            for name, zone, price, *stamp in self.prices[region]
        ]
        return {"SpotPriceHistory": history}

    def get_spot_placement_scores(self, region: str, args: list[str]) -> Any:
        assert "--single-availability-zone" in args
        assert args[args.index("--target-capacity") + 1] == "1"
        regions = args[args.index("--region-names") + 1 : args.index("--region")]
        scores = [
            {"Region": r, "AvailabilityZoneId": zone, "Score": score}
            for zone, score in self.scores.items()
            for r in regions
            if zone.startswith(f"{r}-az")
        ]
        return {"SpotPlacementScores": scores}

    def list_objects_v2(self, region: str, args: list[str]) -> Any:
        bucket, key = (args[args.index(option) + 1] for option in ("--bucket", "--prefix"))
        uri = f"s3://{bucket}/{key}"
        if "--delimiter" in args:
            under = [each.removeprefix(uri) for each in self.objects if each.startswith(uri)]
            directories = sorted({each.split("/")[0] for each in under if "/" in each})
            found = {"CommonPrefixes": [{"Prefix": f"{key}{name}/"} for name in directories]}
            return found if directories else {}
        return (
            {"Contents": [{"Key": key, "ETag": etag(self.objects[uri])}]}
            if uri in self.objects
            else {}
        )

    def _uri(self, args: list[str]) -> str:
        bucket, key = (args[args.index(option) + 1] for option in ("--bucket", "--key"))
        return f"s3://{bucket}/{key}"

    def get_object(self, region: str, args: list[str]) -> Any:
        uri = self._uri(args)
        if uri not in self.objects:
            raise CloudError(
                "aws s3api: An error occurred (NoSuchKey) when calling the GetObject operation: "
                "The specified key does not exist."
            )
        # the file to write the object to follows the key
        Path(args[args.index("--key") + 2]).write_text(self.objects[uri])
        return {"ETag": etag(self.objects[uri]), "ContentLength": len(self.objects[uri])}

    def put_object(self, region: str, args: list[str]) -> Any:
        uri = self._uri(args)
        body = Path(args[args.index("--body") + 1]).read_text()
        if self.before_put:
            self.before_put.pop(0)()
        current = self.objects.get(uri)
        created = "--if-none-match" in args and current is not None
        replaced = "--if-match" in args and (
            current is None or etag(current) != args[args.index("--if-match") + 1]
        )
        if created or replaced:
            self._condition_failed()
        self.objects[uri] = body
        if self.lost_answers:
            # S3 applied the write, the answer was lost, and the CLI's retry finds it changed
            self.lost_answers -= 1
            self._condition_failed()
        return {"ETag": etag(body)}

    def _condition_failed(self) -> None:
        code = self.condition_error
        message = f"An error occurred ({code}) when calling the PutObject operation"
        raise CloudError(f"aws s3api: {message}: {CONDITION_ERRORS[code]}")

    def puts(self, uri: str) -> list[list[str]]:
        """The writes of `uri` that were made, conditional ones that failed included."""
        bucket, key = uri.removeprefix("s3://").split("/", 1)
        return [
            call
            for call in self.operations("put-object")
            if call[call.index("--bucket") + 1] == bucket and call[call.index("--key") + 1] == key
        ]

    def describe_security_groups(self, region: str, args: list[str]) -> Any:
        group = self.groups.get(region)
        return {"SecurityGroups": [{"GroupId": group}] if group else []}

    def create_security_group(self, region: str, args: list[str]) -> Any:
        self.groups[region] = f"sg-{region}"
        return {"GroupId": self.groups[region]}

    def get_parameter(self, region: str, args: list[str]) -> Any:
        return {"Parameter": {"Value": f"ami-{region}"}}

    def describe_images(self, region: str, args: list[str]) -> Any:
        return {"Images": [{"RootDeviceName": "/dev/sda1"}] if region != self.no_image else []}

    no_image = ""

    def create_launch_template(self, region: str, args: list[str]) -> Any:
        sent = json.loads(args[args.index("--cli-input-json") + 1])
        template = f"lt-{len(self.templates)}"
        self.templates[template] = sent["LaunchTemplateData"]
        return {"LaunchTemplate": {"LaunchTemplateId": template}}

    def delete_launch_template(self, region: str, args: list[str]) -> Any:
        self.templates.pop(args[args.index("--launch-template-id") + 1])
        return {}

    def create_fleet(self, region: str, args: list[str]) -> Any:
        """An instant fleet that launches its override `fleet_pick`, or none in a region of
        `no_capacity`. It records the host it launches, or tried to, as the run-instances
        request that it amounts to, so that the tests read what a host is launched with as
        before; a failing or raising "run-instances" of the region fails the request."""
        sent = json.loads(args[args.index("--cli-input-json") + 1])
        [config] = sent["LaunchTemplateConfigs"]
        template = self.templates[config["LaunchTemplateSpecification"]["LaunchTemplateId"]]
        override = config["Overrides"][min(self.fleet_pick, len(config["Overrides"]) - 1)]
        spot = {
            "MaxPrice": override["MaxPrice"],
            "SpotInstanceType": "one-time",
            "InstanceInterruptionBehavior": sent["SpotOptions"]["InstanceInterruptionBehavior"],
        }
        single = {
            **{k: v for k, v in template.items() if k != "UserData"},
            "InstanceType": override["InstanceType"],
            "SubnetId": override["SubnetId"],
            "MinCount": 1,
            "MaxCount": 1,
            "ClientToken": sent["ClientToken"],
            "InstanceMarketOptions": {"MarketType": "spot", "SpotOptions": spot},
            "UserData": base64.b64decode(template["UserData"]).decode(),
        }
        self.calls.append(
            ["ec2", "run-instances", "--region", region, "--cli-input-json", json.dumps(single)]
        )
        if ("run-instances", region) in self.raising:
            raise self.raising["run-instances", region]
        if ("run-instances", region) in self.failing:
            if self.host_after_failure:
                self.hosts[region] = [launched_host("i-0half", self.host_after_failure)]
            raise CloudError(f"aws run-instances: AccessDenied in {region}")
        if region in self.no_capacity:
            errors = [
                {
                    "LaunchTemplateAndOverrides": {"Overrides": each},
                    "Lifecycle": "spot",
                    "ErrorCode": "InsufficientInstanceCapacity",
                    "ErrorMessage": f"no spot capacity of {each['InstanceType']}",
                }
                for each in config["Overrides"]
            ]
            return {"FleetId": "fleet-0", "Errors": errors, "Instances": []}
        launched = {
            "LaunchTemplateAndOverrides": {"Overrides": override},
            "Lifecycle": "spot",
            "InstanceIds": [INSTANCE],
            "InstanceType": override["InstanceType"],
        }
        return {"FleetId": "fleet-0", "Errors": [], "Instances": [launched]}

    def create_schedule(self, region: str, args: list[str]) -> Any:
        return {"ScheduleArn": "arn:aws:scheduler:::schedule/default/x"}

    def terminate_instances(self, region: str, args: list[str]) -> Any:
        return {"TerminatingInstances": []}

    # the Auto Scaling groups by region, as describe-auto-scaling-groups gives them

    def describe_auto_scaling_groups(self, region: str, args: list[str]) -> Any:
        return {"AutoScalingGroups": self.scaling_groups.get(region, [])}

    def create_auto_scaling_group(self, region: str, args: list[str]) -> Any:
        sent = json.loads(args[args.index("--cli-input-json") + 1])
        self.scaling_groups.setdefault(region, []).append({**sent, "Instances": []})
        return {}

    def delete_auto_scaling_group(self, region: str, args: list[str]) -> Any:
        assert "--force-delete" in args
        name = args[args.index("--auto-scaling-group-name") + 1]
        kept = [g for g in self.scaling_groups.get(region, []) if g["AutoScalingGroupName"] != name]
        if len(kept) == len(self.scaling_groups.get(region, [])):
            raise CloudError("aws autoscaling: ValidationError: AutoScalingGroup name not found")
        self.scaling_groups[region] = kept
        return {}

    def describe_scaling_activities(self, region: str, args: list[str]) -> Any:
        assert "--include-deleted-groups" in args
        found = [{"Description": what, "StatusCode": code} for what, code in self.activities]
        return {"Activities": found}

    def suspend_processes(self, region: str, args: list[str]) -> Any:
        return {}

    def put_scheduled_update_group_action(self, region: str, args: list[str]) -> Any:
        return {}

    def set_desired_capacity(self, region: str, args: list[str]) -> Any:
        return {}


def launched_host(instance_id: str, run_id: str, region_type: str = "g4dn.xlarge") -> Any:
    return {
        "InstanceId": instance_id,
        "InstanceType": region_type,
        "State": {"Name": "running"},
        "Tags": [{"Key": RUN_TAG, "Value": run_id}],
    }


@pytest.fixture
def aws() -> FakeAws:
    return FakeAws()


def run(aws: FakeAws, *argv: str) -> None:
    main(list(argv), aws_factory=lambda profile: aws, clock=lambda: NOW)


def run_failing(aws: FakeAws, *argv: str) -> int:
    with pytest.raises(SystemExit) as exit_info:
        run(aws, *argv)
    return int(exit_info.value.code or 0)


def launch_args(hours: str = "9", *loop: str) -> list[str]:
    return [
        "--commit",
        COMMIT,
        "--hours",
        hours,
        "--",
        *(loop or ("--size", "7", "--promotions", "1")),
    ]


def requests(aws: FakeAws) -> list[dict[str, Any]]:
    calls = aws.operations("run-instances")
    return [json.loads(call[call.index("--cli-input-json") + 1]) for call in calls]


def request(aws: FakeAws) -> dict[str, Any]:
    [sent] = requests(aws)
    return sent


def spec(name: str = "g6.xlarge") -> InstanceSpec:
    return InstanceSpec(name, 4, 16384, 22888, "T4" if name.startswith("g4dn") else "L4")


def offer(region: str, zone: str, price: float, name: str = "g6.xlarge") -> Offer:
    return Offer(
        region,
        f"{region}{zone}",
        zone_id(region, zone),
        "subnet",
        "vpc",
        spec(name),
        price,
        "ami",
        "/dev/sda1",
    )


def ledger_lines(aws: FakeAws) -> list[dict[str, Any]]:
    return [json.loads(line) for line in aws.objects[LEDGER].splitlines()]


def ledger_entries(aws: FakeAws) -> list[dict[str, Any]]:
    """The run entries of the ledger, as the dashboard reads them: none that a failed launch
    settled at 0."""
    return runs.ledger_entries([aws.objects[LEDGER]])


# offers and limits


def test_usable_instance_type() -> None:
    assert instance_spec(gpu_type("g6.xlarge")) == InstanceSpec("g6.xlarge", 4, 16384, 22888, "L4")


@pytest.mark.parametrize(
    ("description", "reason"),
    [
        (gpu_type("p4d.24xlarge"), "family p4d"),
        (gpu_type("g6.xlarge", architecture="arm64"), "not x86_64"),
        (gpu_type("g4ad.xlarge", manufacturer="AMD"), "family g4ad"),
        (gpu_type("g6.xlarge", manufacturer="AMD"), "no NVIDIA GPU"),
        (gpu_type("g6f.xlarge", gpu_mib=2861), "2861 MiB of GPU memory, under 6144"),
        (gpu_type("g6.large", vcpus=2), "2 vCPUs, under 4"),
        (gpu_type("g6.xlarge", memory_mib=8192), "8192 MiB of memory, under 16384"),
    ],
)
def test_unusable_instance_type(description: dict[str, Any], reason: str) -> None:
    result = instance_spec(description)
    assert isinstance(result, str)
    assert reason in result


def test_offers_are_ranked_by_price_then_region_zone_and_type() -> None:
    surveys = [
        Survey("us-west-2", (offer("us-west-2", "a", 0.5),)),
        Survey("eu-central-1", (offer("eu-central-1", "b", 0.5), offer("eu-central-1", "a", 0.7))),
        Survey("ap-south-1", (offer("ap-south-1", "a", 0.5, "g6.2xlarge"),)),
    ]
    order = [(o.region, o.zone, o.price) for o in ranked(surveys)]
    assert order == [
        ("ap-south-1", "ap-south-1a", 0.5),
        ("eu-central-1", "eu-central-1b", 0.5),
        ("us-west-2", "us-west-2a", 0.5),
        ("eu-central-1", "eu-central-1a", 0.7),
    ]


def test_offers_are_ranked_by_the_cost_of_a_game() -> None:
    """An L4 plays 2.9 times as fast as a T4; a GPU that was not measured counts as a T4. A
    reclaim no longer loses the games being played, so this holds for every size."""
    paris = (
        offer("eu-west-3", "a", 0.0633, "g4dn.xlarge"),
        offer("eu-west-3", "c", 0.1033),
        offer("eu-west-3", "b", 0.2200),
        offer("eu-west-3", "a", 0.0600, "g5.xlarge"),
    )
    order = [o.price for o in ranked([Survey("eu-west-3", paris)])]
    assert order == [0.1033, 0.0600, 0.0633, 0.2200]


def west_3(*priced: tuple[str, float]) -> list[Survey]:
    return [Survey("eu-west-3", tuple(offer("eu-west-3", zone, price) for zone, price in priced))]


def west_3_scores(**scores: int) -> dict[str, int]:
    return {zone_id("eu-west-3", zone): score for zone, score in scores.items()}


def test_offers_of_one_price_go_by_placement_score_the_best_first() -> None:
    surveys = west_3(("a", 0.0615), ("b", 0.0615), ("c", 0.0615))
    order = [(o.zone, o.score) for o in ranked(surveys, west_3_scores(a=8, b=9, c=9))]
    assert order == [("eu-west-3b", 9), ("eu-west-3c", 9), ("eu-west-3a", 8)]


def test_a_better_placement_score_never_buys_a_dearer_offer() -> None:
    surveys = west_3(("a", 0.0600), ("b", 0.0615))
    assert [o.zone for o in ranked(surveys, west_3_scores(a=3, b=9))] == [
        "eu-west-3a",
        "eu-west-3b",
    ]


def test_an_offer_without_a_score_goes_after_the_scored_offers_of_its_price() -> None:
    surveys = west_3(("c", 0.0615), ("a", 0.0615), ("b", 0.0615), ("d", 0.07))
    order = [(o.zone, o.score) for o in ranked(surveys, west_3_scores(a=2, b=4, d=9))]
    assert order == [("eu-west-3b", 4), ("eu-west-3a", 2), ("eu-west-3c", None), ("eu-west-3d", 9)]


def test_placement_scores_ask_once_for_the_regions_of_the_cheapest_offers() -> None:
    calls: list[list[str]] = []

    def scores_aws(args: Sequence[str], stdin: str | None = None) -> str:
        calls.append(list(args))
        return json.dumps({"SpotPlacementScores": [{"AvailabilityZoneId": "z", "Score": 7}]})

    # 12 regions, the later the cheaper: r11 is the cheapest and offers another type
    surveys = [
        Survey(f"r{i:02}", (offer(f"r{i:02}", "a", 0.2 - i / 100, "gr6" if i == 11 else "g6"),))
        for i in range(12)
    ]
    assert placement_scores(scores_aws, surveys) == {"z": 7}
    [args] = calls
    regions = args[args.index("--region-names") + 1 : args.index("--region")]
    # the 10 regions with the cheapest offers, sorted
    assert regions == [f"r{i:02}" for i in range(2, 12)]
    types = args[args.index("--instance-types") + 1 : args.index("--target-capacity")]
    assert types == ["g6", "gr6"]
    assert args[args.index("--region") + 1] == "r11"


@pytest.mark.parametrize(
    ("price", "factor", "expected"), [(0.65, 1.2, 0.78), (0.6481, 1.2, 0.7778), (0.5, 1.0, 0.5)]
)
def test_max_price_is_rounded_up_to_a_hundredth_of_a_cent(
    price: float, factor: float, expected: float
) -> None:
    assert max_price(price, factor) == pytest.approx(expected)


def test_reserved_cost_is_hours_times_max_price_and_overhead() -> None:
    assert Reservation(9, 0.78, 0.02).usd == pytest.approx(7.2)
    assert Reservation(0.5, 1.1, 0).usd == pytest.approx(0.55)
    assert Reservation(2, 0.5).usd == pytest.approx(2 * (0.5 + OVERHEAD))


def test_the_overhead_is_the_root_volume_and_the_public_ipv4_address() -> None:
    assert OVERHEAD_USD_PER_HOUR == pytest.approx(OVERHEAD)


def test_a_run_at_the_limits_is_allowed() -> None:
    check_limits(Reservation(10, 1.0, 0), Limits(10, 30), 20)


def test_a_run_over_the_run_limit_is_refused() -> None:
    with pytest.raises(CloudError, match=r"10\.01 USD .* per-run limit of 10\.00 USD"):
        check_limits(Reservation(1, 10.01, 0), Limits(10, 30), 0)


def test_a_run_over_the_monthly_limit_is_refused() -> None:
    with pytest.raises(CloudError, match=r"25\.00 USD .*5\.01 USD .*30\.01 USD.*30\.00 USD"):
        check_limits(Reservation(1, 5.01, 0), Limits(10, 30), 25)


def test_reserved_costs_of_the_ledger_are_summed() -> None:
    ledger = '{"reserved_usd": 7.02}\n{"reserved_usd": 0.5}\n'
    assert month_cost(ledger).usd == pytest.approx(7.52)
    assert month_cost(ledger).reserved_usd == pytest.approx(7.52)
    assert month_cost("").usd == 0


@pytest.mark.parametrize(
    "line",
    [
        '{"run_id": "x"}',
        '{"run_id": 1, "settled_usd": 0}',
        '{"settled_usd": "x"}',
        "[1]",
        # a settlement's cost is a finite number of USD, 0 or more
        '{"run_id": "x", "settled_usd": -1}',
        '{"run_id": "x", "settled_usd": NaN}',
        '{"run_id": "x", "settled_usd": Infinity}',
        '{"run_id": "x", "settled_usd": null}',
        '{"run_id": "x", "settled_usd": "0.3"}',
        '{"run_id": "x", "settled_usd": true}',
        # and so is a reservation's
        '{"run_id": "x", "launched_at": "2026-12-09T12:00:00Z", "reserved_usd": NaN}',
        '{"reserved_usd": -1}',
        '{"reserved_usd": Infinity}',
        '{"reserved_usd": true}',
    ],
)
def test_a_ledger_line_that_is_not_an_entry_fails(line) -> None:
    with pytest.raises(CloudError, match="not an entry"):
        month_cost(f'{{"reserved_usd": 1}}\n{line}\n')


def reserved(run_id: str, usd: float) -> str:
    return json.dumps(
        {"run_id": run_id, "launched_at": "2026-12-09T12:00:00Z", "reserved_usd": usd}
    )


def settled(run_id: str, usd: float) -> str:
    return json.dumps({"run_id": run_id, "settled_usd": usd, "settled_at": "2026-12-09T14:00:00Z"})


def test_a_month_counts_the_settled_cost_of_a_settled_run_and_the_reservation_of_others() -> None:
    # reserved 2.0, reclaimed at a cost of 0.30; a 1.0 run still running
    ledger = "\n".join([reserved("a", 2.0), reserved("b", 1.0), settled("a", 0.3)]) + "\n"
    cost = month_cost(ledger)
    assert cost.usd == pytest.approx(1.3)
    assert cost.reserved_usd == pytest.approx(3.0)
    assert cost.settled_usd == pytest.approx(0.3)


def test_a_run_counts_its_latest_settlement() -> None:
    ledger = "\n".join([reserved("a", 2.0), settled("a", 0.5), settled("a", 0.3)])
    assert month_cost(ledger).usd == pytest.approx(0.3)


def test_a_run_that_no_dashboard_settled_counts_its_reservation() -> None:
    assert month_cost(reserved("a", 2.0)).usd == pytest.approx(2.0)


def test_a_settlement_settles_the_latest_reservation_of_its_run_only() -> None:
    # the offers of one launch share its run id: the first failed and was settled at 0
    ledger = "\n".join([reserved("a", 2.0), settled("a", 0), reserved("a", 2.5)])
    cost = month_cost(ledger)
    assert cost.usd == pytest.approx(2.5)
    # the reservation released by the failed launch is not one of a run that launched
    assert cost.reserved_usd == pytest.approx(2.5)
    assert month_cost(f"{ledger}\n{settled('a', 0.4)}").usd == pytest.approx(0.4)


def test_the_runs_view_leaves_out_a_settlement_that_is_not_an_entry() -> None:
    ledger = "\n".join([reserved("a", 2.0), settled("a", -1), settled("a", float("nan"))])
    [entry] = runs.ledger_entries([ledger])
    assert "settled_usd" not in entry


# the relaunch claim

CLAIM = f"s3://{BUCKET}/{relaunch_claim_key(RUN_ID)}"
# twice the interval of the relaunch tries
STALE = timedelta(minutes=40)


def claim(aws: FakeAws, dashboard: str) -> Claim:
    return claim_relaunch(aws, BUCKET, "eu-central-1", RUN_ID, dashboard, NOW, STALE)


def held(aws: FakeAws) -> Claim | None:
    return read_claim(aws.objects[CLAIM])


def test_a_claim_is_created_only_where_there_is_none(aws) -> None:
    assert claim(aws, "a") == Claim("a", NOW) == held(aws)
    [write] = aws.puts(CLAIM)
    assert write[write.index("--if-none-match") + 1] == "*"


def test_the_holder_refreshes_its_claim(aws) -> None:
    aws.objects[CLAIM] = Claim("a", NOW - timedelta(minutes=20)).text()
    assert claim(aws, "a") == Claim("a", NOW) == held(aws)
    [write] = aws.puts(CLAIM)
    assert "--if-match" in write


@pytest.mark.parametrize(("minutes", "holder"), [(39, "gone"), (40, "gone"), (41, "a")])
def test_a_claim_not_refreshed_for_40_minutes_is_taken_over(aws, minutes, holder) -> None:
    aws.objects[CLAIM] = Claim("gone", NOW - timedelta(minutes=minutes)).text()
    assert claim(aws, "a").dashboard == holder
    found = held(aws)
    assert found is not None and found.dashboard == holder


def test_two_dashboards_that_take_over_a_stale_claim_leave_one_holder(aws) -> None:
    aws.objects[CLAIM] = Claim("gone", NOW - timedelta(minutes=41)).text()
    # dashboard b takes the claim over between a's read of it and a's write
    aws.before_put.append(lambda: aws.objects.update({CLAIM: Claim("b", NOW).text()}))
    assert claim(aws, "a") == Claim("b", NOW) == held(aws)


def test_an_object_that_is_no_claim_of_a_dashboard_is_taken_over(aws) -> None:
    aws.objects[CLAIM] = "not json\n"
    assert claim(aws, "a") == Claim("a", NOW) == held(aws)


def test_survey_keeps_zones_with_a_default_subnet_and_types_within_the_quota(aws) -> None:
    survey = survey_region(aws, "us-east-1", NOW)
    assert [(o.zone, o.spec.name, o.price) for o in survey.offers] == [
        ("us-east-1a", "g6.xlarge", 0.55)
    ]
    assert "us-east-1: g6.12xlarge needs 48 vCPUs, over the spot G quota of 16" in survey.exclusions
    assert any(reason.startswith("g6f.large:") for reason in survey.exclusions)


def test_survey_excludes_a_region_without_default_vpc_or_quota(aws) -> None:
    aws.default_vpc["us-east-1"] = False
    aws.quota["us-west-2"] = 0
    assert survey_region(aws, "us-east-1", NOW).exclusions == ("us-east-1: no default VPC",)
    assert survey_region(aws, "us-west-2", NOW).exclusions == (
        "us-west-2: spot G quota of 0 vCPUs",
    )


def test_survey_excludes_a_region_without_default_subnet(aws) -> None:
    aws.subnet_zones["us-west-2"] = ""
    survey = survey_region(aws, "us-west-2", NOW)
    assert survey.offers == ()
    assert "us-west-2: no default subnet in vpc-us-west-2" in survey.exclusions


def test_survey_excludes_a_region_whose_calls_fail(aws) -> None:
    aws.failing.add(("get-service-quota", "us-west-2"))
    survey = survey_region(aws, "us-west-2", NOW)
    assert survey.offers == ()
    assert "AccessDenied" in survey.exclusions[0]
    assert survey.errors == survey.exclusions


def test_survey_takes_the_newest_price_of_a_type_in_a_zone(aws) -> None:
    aws.prices["us-west-2"] = [
        ("g4dn.xlarge", "a", "0.4000", "2026-12-09T09:00:00+00:00"),
        ("g4dn.xlarge", "a", "0.5600", "2026-12-09T08:00:00+00:00"),
    ]
    assert [o.price for o in survey_region(aws, "us-west-2", NOW).offers] == [0.4]


def test_survey_resolves_the_ami_of_the_region(aws) -> None:
    [found] = survey_region(aws, "us-west-2", NOW).offers
    assert (found.image_id, found.root_device) == ("ami-us-west-2", "/dev/sda1")


def test_survey_excludes_a_region_without_the_ami(aws) -> None:
    aws.failing.add(("get-parameter", "us-west-2"))
    aws.no_image = "us-east-1"
    assert survey_region(aws, "us-west-2", NOW).errors
    survey = survey_region(aws, "us-east-1", NOW)
    assert survey.offers == ()
    assert survey.errors == ("us-east-1: no image ami-us-east-1",)


# the I/O matrix of cloud-run


def test_run_launches_the_cheapest_offer_and_records_it(aws, capsys) -> None:
    run(aws, *launch_args("9"))
    sent = request(aws)
    assert sent["InstanceType"] == "g6.xlarge"
    assert sent["SubnetId"] == "subnet-us-east-1a"
    assert sent["ImageId"] == "ami-us-east-1"
    assert sent["InstanceMarketOptions"] == {
        "MarketType": "spot",
        "SpotOptions": {
            "MaxPrice": "0.6600",
            "SpotInstanceType": "one-time",
            "InstanceInterruptionBehavior": "terminate",
        },
    }
    assert sent["InstanceInitiatedShutdownBehavior"] == "terminate"
    assert sent["BlockDeviceMappings"][0]["Ebs"]["DeleteOnTermination"] is True
    assert sent["IamInstanceProfile"] == {"Name": "go3d-training"}
    assert sent["SecurityGroupIds"] == ["sg-us-east-1"]
    assert "KeyName" not in sent
    assert sent["ClientToken"] == f"{RUN_ID}-0"
    tags = {tag["Key"]: tag["Value"] for tag in sent["TagSpecifications"][0]["Tags"]}
    assert tags[RUN_TAG] == RUN_ID
    script = sent["UserData"]
    assert f"set -- --size 7 --promotions 1 --bucket {BUCKET}\n" in script
    assert f"DEADLINE={int(NOW.timestamp()) + 9 * 3600}\n" in script
    [entry] = ledger_entries(aws)
    assert entry["reserved_usd"] == pytest.approx((9 + GRACE_HOURS) * (0.66 + OVERHEAD), abs=1e-4)
    assert entry["hours"] == pytest.approx(9 + GRACE_HOURS)
    assert entry["overhead_usd_per_hour"] == pytest.approx(OVERHEAD, abs=1e-6)
    assert entry["instance_type"] == "g6.xlarge"
    assert entry["region"] == "us-east-1"
    output = capsys.readouterr().out
    assert "cheapest offers" in output
    assert "choice: g6.xlarge in us-east-1a" in output
    assert f"launched {INSTANCE} in us-east-1" in output


def test_run_schedules_the_termination_after_the_deadline(aws) -> None:
    run(aws, *launch_args("9"))
    [call] = aws.operations("create-schedule")
    option = {name: call[call.index(name) + 1] for name in call if name.startswith("--")}
    assert option["--region"] == "us-east-1"
    assert option["--schedule-expression"] == "at(2026-12-09T21:10:00)"
    assert option["--schedule-expression-timezone"] == "UTC"
    assert option["--action-after-completion"] == "DELETE"
    target = json.loads(option["--target"])
    assert target["Arn"] == TERMINATE_TARGET
    assert target["RoleArn"] == f"arn:aws:iam::{ACCOUNT}:role/go3d-training-terminate"
    assert json.loads(target["Input"]) == {"InstanceIds": [INSTANCE]}
    [launch] = [i for i, c in enumerate(aws.calls) if c[1] == "run-instances"]
    assert aws.calls.index(call) > launch


def test_without_a_schedule_the_host_is_terminated_and_the_next_offer_tried(aws, capsys) -> None:
    aws.failing.add(("create-schedule", "us-east-1"))
    run(aws, *launch_args())
    [call] = aws.operations("terminate-instances")
    assert call[call.index("--instance-ids") + 1] == INSTANCE
    assert "us-east-1" in call
    assert [sent["ClientToken"] for sent in requests(aws)] == [f"{RUN_ID}-0", f"{RUN_ID}-1"]
    assert [entry["region"] for entry in ledger_entries(aws)] == ["eu-central-1"]
    output = capsys.readouterr().out
    assert f"so {INSTANCE} was terminated" in output
    assert f"launched {INSTANCE} in eu-central-1" in output


def test_when_no_region_can_schedule_every_host_is_terminated(aws, capsys) -> None:
    aws.failing |= {("create-schedule", region) for region in REGIONS}
    assert run_failing(aws, *launch_args()) == 1
    assert "every launch failed" in capsys.readouterr().err
    assert len(aws.operations("terminate-instances")) == len(requests(aws)) == 4
    assert [line.get("settled_usd") for line in ledger_lines(aws)] == [None, 0] * 4
    assert month_cost(aws.objects[LEDGER]).usd == 0


def test_an_interruption_before_the_schedule_terminates_the_host(aws) -> None:
    aws.raising["create-schedule", "us-east-1"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        run(aws, *launch_args())
    [call] = aws.operations("terminate-instances")
    assert call[call.index("--instance-ids") + 1] == INSTANCE
    assert len(requests(aws)) == 1


def test_a_host_that_cannot_be_terminated_is_named(aws, capsys) -> None:
    aws.failing |= {("create-schedule", "us-east-1"), ("terminate-instances", "us-east-1")}
    assert run_failing(aws, *launch_args()) == 1
    assert f"{INSTANCE} in us-east-1 could not be terminated" in capsys.readouterr().err


def test_the_ledger_is_written_before_the_launch(aws) -> None:
    run(aws, *launch_args())
    writes = [i for i, call in enumerate(aws.calls) if call[1] == "put-object"]
    [launch] = [i for i, call in enumerate(aws.calls) if call[1] == "run-instances"]
    assert writes and writes[0] < launch


def test_the_first_ledger_of_a_month_is_created_only_if_there_is_none(aws) -> None:
    run(aws, *launch_args())
    [write] = aws.puts(LEDGER)
    assert write[write.index("--if-none-match") + 1] == "*"


def test_an_append_is_conditional_on_the_ledger_it_read(aws) -> None:
    aws.objects[LEDGER] = '{"reserved_usd": 5.0}\n'
    run(aws, *launch_args())
    [write] = aws.puts(LEDGER)
    assert write[write.index("--if-match") + 1] == etag('{"reserved_usd": 5.0}\n')


@pytest.mark.parametrize("code", ["PreconditionFailed", "ConditionalRequestConflict"])
def test_concurrent_appends_keep_both_entries(aws, code) -> None:
    # another launch appends between this one's read of the ledger and its write
    aws.condition_error = code
    aws.objects[LEDGER] = '{"reserved_usd": 5.0}\n'
    other = json.dumps({"run_id": "other", "reserved_usd": 4.0})
    aws.before_put.append(lambda: aws.objects.update({LEDGER: aws.objects[LEDGER] + other + "\n"}))
    run(aws, *launch_args())
    assert [entry["reserved_usd"] for entry in ledger_lines(aws)] == [
        5.0,
        4.0,
        pytest.approx((9 + GRACE_HOURS) * (0.66 + OVERHEAD), abs=1e-4),
    ]
    assert len(aws.puts(LEDGER)) == 2


def test_a_concurrent_append_over_the_limit_is_refused_after_the_reread(aws, capsys) -> None:
    # the plan fits 6.20 USD in the month; another launch takes 20 USD before this one writes
    aws.objects[LEDGER] = '{"reserved_usd": 5.0}\n'
    other = json.dumps({"run_id": "other", "reserved_usd": 20.0})
    aws.before_put.append(lambda: aws.objects.update({LEDGER: aws.objects[LEDGER] + other + "\n"}))
    assert run_failing(aws, *launch_args("9")) == 1
    error = capsys.readouterr().err
    assert "25.00 USD settled or reserved this month plus 6.20 USD" in error
    assert not aws.operations("run-instances")
    assert aws.objects[LEDGER] == '{"reserved_usd": 5.0}\n' + other + "\n"


@pytest.mark.parametrize("ledger", ["", '{"reserved_usd": 5.0}\n'])
def test_an_append_that_s3_applied_before_a_failed_answer_is_not_appended_again(aws, ledger):
    if ledger:
        aws.objects[LEDGER] = ledger
    aws.lost_answers = 1
    run(aws, *launch_args())
    assert len(aws.puts(LEDGER)) == 1
    assert len(ledger_entries(aws)) == 1
    assert len(ledger_lines(aws)) == (2 if ledger else 1)
    assert len(requests(aws)) == 1


def test_a_concurrent_first_ledger_of_the_month_is_appended_to(aws) -> None:
    other = json.dumps({"run_id": "other", "reserved_usd": 4.0}) + "\n"
    aws.before_put.append(lambda: aws.objects.update({LEDGER: other}))
    run(aws, *launch_args())
    assert [entry["reserved_usd"] for entry in ledger_lines(aws)][0] == 4.0
    assert len(ledger_lines(aws)) == 2


def test_a_ledger_that_keeps_changing_fails_the_launch(aws, capsys) -> None:
    def another() -> None:
        aws.objects[LEDGER] = aws.objects.get(LEDGER, "") + '{"reserved_usd": 0.1}\n'

    aws.before_put.extend([another] * 10)
    assert run_failing(aws, *launch_args()) == 1
    assert "changed 10 times while it was written" in capsys.readouterr().err
    assert not aws.operations("run-instances")


def test_run_reuses_the_security_group_of_the_region(aws) -> None:
    aws.groups["us-east-1"] = "sg-existing"
    run(aws, *launch_args())
    assert request(aws)["SecurityGroupIds"] == ["sg-existing"]
    assert not aws.operations("create-security-group")


def test_run_appends_to_the_month_ledger(aws) -> None:
    aws.objects[LEDGER] = '{"reserved_usd": 5.0}\n'
    run(aws, *launch_args("1"))
    assert [entry["reserved_usd"] for entry in ledger_lines(aws)] == [
        5.0,
        pytest.approx((1 + GRACE_HOURS) * (0.66 + OVERHEAD), abs=1e-4),
    ]


def test_over_run_limit_launches_nothing(aws, capsys) -> None:
    assert run_failing(aws, *launch_args("16")) == 1
    error = capsys.readouterr().err
    assert "10.93 USD (16.17 h at 0.6600 USD/h spot max plus 0.0160 USD/h overhead)" in error
    assert "per-run limit of 10.00 USD" in error
    assert not aws.operations("run-instances")
    assert LEDGER not in aws.objects


def test_over_month_launches_nothing(aws, capsys) -> None:
    aws.objects[LEDGER] = '{"reserved_usd": 25.0}\n'
    assert run_failing(aws, *launch_args("9")) == 1
    error = capsys.readouterr().err
    assert "25.00 USD settled or reserved this month plus 6.20 USD" in error
    assert "31.20 USD, over the monthly limit of 30.00 USD" in error
    assert not aws.operations("run-instances")
    assert aws.objects[LEDGER] == '{"reserved_usd": 25.0}\n'


def test_a_running_host_of_the_size_launches_nothing(aws, capsys) -> None:
    aws.hosts["us-west-2"] = [launched_host("i-0running", "20261208T090000Z-7-abcdef0")]
    assert run_failing(aws, *launch_args()) == 1
    error = capsys.readouterr().err
    assert "training host i-0running (g4dn.xlarge in us-west-2" in error
    assert "20261208T090000Z-7-abcdef0" in error
    assert not aws.operations("run-instances")
    [call] = [c for c in aws.operations("describe-instances") if "us-west-2" in c]
    assert f"Name=instance-state-name,Values={','.join(ACTIVE_STATES)}" in call
    assert not aws.operations("describe-vpcs")


def test_a_running_host_of_another_size_launches_all_the_same(aws) -> None:
    aws.hosts["us-west-2"] = [launched_host("i-0running", "20261208T090000Z-9-abcdef0")]
    run(aws, *launch_args())
    assert len(aws.operations("run-instances")) == 1


def test_a_host_whose_run_id_has_no_size_holds_up_every_size(aws, capsys) -> None:
    aws.hosts["us-west-2"] = [launched_host("i-0running", "by-hand")]
    assert run_failing(aws, *launch_args()) == 1
    assert "training host i-0running" in capsys.readouterr().err
    assert not aws.operations("run-instances")


def test_a_plan_to_queue_names_the_hosts_of_its_size_instead_of_refusing(aws) -> None:
    other = launched_host("i-0other", "20261208T090000Z-9-abcdef0")
    busy = launched_host("i-0running", "20261208T090000Z-7-abcdef0")
    aws.hosts["us-west-2"] = [other, busy]
    options = parse_options(launch_args())
    plan = plan_run(options, aws, NOW, lambda line: None, queue_ok=True)
    assert [host.instance_id for host in plan.busy] == ["i-0running"]
    assert plan.busy[0].size == 7
    assert plan.offers
    aws.objects[generation_zero(BUCKET, 5)] = "model"
    assert plan_run(replace(options, size=5), aws, NOW, lambda line: None).busy == ()


def test_a_region_whose_hosts_cannot_be_listed_launches_nothing(aws, capsys) -> None:
    aws.failing.add(("describe-instances", "us-west-2"))
    assert run_failing(aws, *launch_args()) == 1
    assert "cannot check for a training host in us-west-2" in capsys.readouterr().err
    assert not aws.operations("run-instances")


def test_no_offer_launches_nothing_and_lists_the_exclusions(aws, capsys) -> None:
    aws.default_vpc["eu-central-1"] = False
    aws.quota["us-east-1"] = 0
    aws.quota["us-west-2"] = 2
    assert run_failing(aws, *launch_args()) == 1
    error = capsys.readouterr().err
    assert "no usable spot offer" in error
    assert "eu-central-1: no default VPC" in error
    assert "us-east-1: spot G quota of 0 vCPUs" in error
    assert "us-west-2: spot G quota of 2 vCPUs" in error
    assert not aws.operations("run-instances")


def test_a_size_without_generation_zero_in_the_bucket_launches_nothing(aws, capsys) -> None:
    assert run_failing(aws, *launch_args("9", "--size", "9", "--promotions", "1")) == 1
    assert f"no generation 0 at {generation_zero(BUCKET, 9)}" in capsys.readouterr().err
    assert not aws.operations("run-instances")
    assert LEDGER not in aws.objects


def test_regions_excluded_by_aws_errors_are_shown_with_the_offers(aws, capsys) -> None:
    aws.failing.add(("get-service-quota", "us-west-2"))
    run(aws, "--dry-run", *launch_args())
    assert "1 regions excluded by AWS errors: us-west-2" in capsys.readouterr().out


def test_missing_limits_launch_nothing(aws, capsys) -> None:
    del aws.parameters[MONTH_LIMIT]
    assert run_failing(aws, *launch_args()) == 1
    assert f"no SSM parameter {MONTH_LIMIT}" in capsys.readouterr().err
    assert not aws.operations("run-instances")


@pytest.mark.parametrize(("usd", "value"), [(50.0, "50"), (11.38, "11.38")])
def test_the_monthly_limit_is_written_where_the_limits_are_read(aws, usd, value) -> None:
    options = parse_options(launch_args())
    write_month_limit(aws, options, usd)
    [put] = aws.operations("put-parameter")
    assert put[put.index("--region") + 1] == options.stack_region
    assert put[put.index("--type") + 1] == "String"
    assert aws.parameters[MONTH_LIMIT] == value
    assert read_limits(aws, options) == Limits(10.0, usd)


def test_the_monthly_limit_of_another_environment_is_its_own(aws) -> None:
    options = parse_options(["--environment", "staging", *launch_args()])
    write_month_limit(aws, options, 40.0)
    assert aws.parameters["/go3d-staging/training/month-limit-usd"] == "40"
    assert aws.parameters[MONTH_LIMIT] == "30"


def test_a_failed_launch_settles_its_entry_at_0_and_tries_the_next_offer(aws, capsys) -> None:
    aws.objects[LEDGER] = '{"reserved_usd": 5.0}\n'
    aws.failing.add(("run-instances", "us-east-1"))
    run(aws, *launch_args())
    assert [request["InstanceType"] for request in requests(aws)] == ["g6.xlarge", "g6.xlarge"]
    lines = ledger_lines(aws)
    assert [line.get("region") for line in lines] == [None, "us-east-1", None, "eu-central-1"]
    # nothing is removed: the release is a line of its own, and the failed launch counts 0
    assert lines[2] == {"run_id": RUN_ID, "settled_usd": 0, "settled_at": "2026-12-09T12:00:00Z"}
    assert month_cost(aws.objects[LEDGER]).usd == pytest.approx(5.0 + lines[3]["reserved_usd"])
    output = capsys.readouterr().out
    assert "launch failed: g6.xlarge in us-east-1a" in output
    assert f"launched {INSTANCE} in eu-central-1" in output


def test_when_every_launch_fails_each_entry_is_settled_at_0(aws, capsys) -> None:
    aws.objects[LEDGER] = '{"reserved_usd": 5.0}\n'
    aws.failing |= {("run-instances", region) for region in REGIONS}
    assert run_failing(aws, *launch_args()) == 1
    error = capsys.readouterr().err
    assert "every launch failed" in error
    for attempt in ("us-east-1a", "us-west-2a", "eu-central-1a", "eu-central-1b"):
        assert attempt in error
    assert aws.objects[LEDGER].startswith('{"reserved_usd": 5.0}\n')
    assert [line.get("settled_usd") for line in ledger_lines(aws)] == [None] + [None, 0] * 4
    assert month_cost(aws.objects[LEDGER]).usd == 5.0
    assert not aws.operations("create-schedule")


def test_a_later_offer_over_the_limit_is_not_launched(aws, capsys) -> None:
    # 14.6 h: the first offer reserves 9.98 USD, the others more than 10
    aws.failing.add(("run-instances", "us-east-1"))
    assert run_failing(aws, *launch_args("14.6")) == 1
    error = capsys.readouterr().err
    assert "every launch failed" in error
    assert len(requests(aws)) == 1


def test_a_failed_launch_that_left_a_host_keeps_the_reservation(aws, capsys) -> None:
    aws.failing.add(("run-instances", "us-east-1"))
    aws.host_after_failure = RUN_ID
    assert run_failing(aws, *launch_args()) == 1
    error = capsys.readouterr().err
    assert "training host i-0half" in error
    assert "it was terminated, and the ledger keeps the reservation" in error
    [call] = aws.operations("terminate-instances")
    assert call[call.index("--instance-ids") + 1] == "i-0half"
    assert len(ledger_entries(aws)) == 1
    assert len(requests(aws)) == 1


def test_a_left_host_that_cannot_be_terminated_is_named(aws, capsys) -> None:
    aws.failing |= {("run-instances", "us-east-1"), ("terminate-instances", "us-east-1")}
    aws.host_after_failure = RUN_ID
    assert run_failing(aws, *launch_args()) == 1
    assert "i-0half in us-east-1 could not be terminated" in capsys.readouterr().err


def test_a_security_group_failure_tries_the_next_offer(aws, capsys) -> None:
    aws.failing.add(("create-security-group", "us-east-1"))
    run(aws, *launch_args())
    assert [sent["SubnetId"] for sent in requests(aws)] == ["subnet-eu-central-1a"]
    assert [entry["region"] for entry in ledger_entries(aws)] == ["eu-central-1"]
    assert "no security group" in capsys.readouterr().out


def test_a_dry_run_writes_and_launches_nothing(aws, capsys) -> None:
    objects = dict(aws.objects)
    run(aws, "--dry-run", *launch_args())
    assert "dry run" in capsys.readouterr().out
    assert not aws.operations("run-instances")
    assert not aws.operations("create-security-group")
    assert aws.objects == objects


# the spot bid


def bid_prices(aws: FakeAws) -> None:
    """Offers at 0.50, 0.60 and 0.80 USD/h."""
    aws.prices = {
        "eu-central-1": [("g6.xlarge", "a", "0.8000")],
        "us-east-1": [("g6.xlarge", "a", "0.5000")],
        "us-west-2": [("g4dn.xlarge", "a", "0.6000")],
    }


def bid_args(bid: str, hours: str = "9") -> list[str]:
    return ["--max-price", bid, *launch_args(hours)]


def test_without_a_bid_the_max_price_is_the_price_times_the_factor(aws) -> None:
    bid_prices(aws)
    options = parse_options(launch_args())
    assert options.max_price is None
    plan = plan_run(options, aws, NOW, lambda line: None)
    # the L4 at 0.80 is cheaper per game than the T4 at 0.60
    assert [o.price for o in plan.offers] == [0.5, 0.8, 0.6]
    assert reserve(plan.offers[0], options).max_price == pytest.approx(0.6)


def test_a_bid_leaves_out_the_dearer_offers_and_is_the_reservation_of_each(aws) -> None:
    bid_prices(aws)
    options = parse_options(bid_args("0.65"))
    lines: list[str] = []
    plan = plan_run(options, aws, NOW, lines.append)
    assert [o.price for o in plan.offers] == [0.5, 0.6]
    assert {reserve(o, options).max_price for o in plan.offers} == {0.65}
    output = "\n".join(lines)
    assert "spot bid 0.6500 USD/h" in output
    assert "at 0.6500 USD/h spot max" in output


def test_a_launch_with_a_bid_bids_it_and_records_it(aws) -> None:
    bid_prices(aws)
    run(aws, *bid_args("0.65"))
    assert request(aws)["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"] == "0.6500"
    [entry] = ledger_entries(aws)
    assert entry["max_price_usd"] == 0.65
    assert entry["spot_price_usd"] == 0.5
    assert entry["reserved_usd"] == pytest.approx((9 + GRACE_HOURS) * (0.65 + OVERHEAD), abs=1e-4)
    an_hour_in = runs.cloud_run(entry, None, "running", NOW + timedelta(hours=1))
    assert an_hour_in.cost_usd == pytest.approx(0.65 + OVERHEAD, abs=1e-6)


def test_a_bid_below_every_offer_is_refused_and_writes_nothing(aws, capsys) -> None:
    bid_prices(aws)
    assert run_failing(aws, *bid_args("0.4")) == 1
    error = capsys.readouterr().err
    expected = "no spot offer at or below the bid of 0.4000 USD/h; the cheapest is 0.5000 USD/h"
    assert expected in error
    assert not aws.operations("run-instances")
    assert LEDGER not in aws.objects


def test_an_offer_at_the_bid_is_kept(aws) -> None:
    bid_prices(aws)
    plan = plan_run(parse_options(bid_args("0.5")), aws, NOW, lambda line: None)
    assert [o.price for o in plan.offers] == [0.5]


def test_an_offer_over_the_limits_gives_way_to_one_within_them(aws) -> None:
    """The L4 is cheaper per game, but its 9 h would reserve more than the run's 10 USD."""
    aws.prices = {
        "eu-central-1": [("g6.xlarge", "a", "1.0000")],
        "us-east-1": [("g4dn.xlarge", "a", "0.6000")],
        "us-west-2": [],
    }
    plan = plan_run(parse_options(launch_args()), aws, NOW, lambda line: None)
    assert [o.spec.name for o in plan.offers] == ["g4dn.xlarge"]


def test_a_plan_keeps_the_t4_as_the_fallback_of_many_l4_offers(aws) -> None:
    aws.prices = {
        "eu-central-1": [("g6.xlarge", zone, "0.1000") for zone in "abc"],
        "us-east-1": [("g6.xlarge", zone, "0.1100") for zone in "ab"],
        "us-west-2": [("g6.xlarge", "b", "0.1200"), ("g4dn.xlarge", "a", "0.0600")],
    }
    plan = plan_run(parse_options(launch_args()), aws, NOW, lambda line: None)
    assert [o.spec.name for o in plan.offers] == ["g6.xlarge"] * 6 + ["g4dn.xlarge"]


def test_an_instance_type_leaves_out_the_offers_of_the_others(aws) -> None:
    bid_prices(aws)
    options = parse_options(["--instance-type", "g6.xlarge", *launch_args()])
    plan = plan_run(options, aws, NOW, lambda line: None)
    assert [(o.spec.name, o.price) for o in plan.offers] == [("g6.xlarge", 0.5), ("g6.xlarge", 0.8)]
    # the placement scores are asked for that type alone
    [scores] = aws.operations("get-spot-placement-scores")
    assert "g6.xlarge" in scores
    assert "g4dn.xlarge" not in scores


def test_a_gpu_leaves_out_the_offers_of_the_others(aws) -> None:
    bid_prices(aws)
    options = parse_options(["--instance-type", "T4", *launch_args()])
    plan = plan_run(options, aws, NOW, lambda line: None)
    assert {o.spec.name for o in plan.offers} == {"g4dn.xlarge"}


def test_the_ledger_keeps_the_host_choice(aws) -> None:
    bid_prices(aws)
    run(aws, "--instance-type", "L4", *launch_args())
    [entry] = ledger_entries(aws)
    assert entry["host_choice"] == "L4"


def test_an_instance_type_without_an_offer_is_refused_and_writes_nothing(aws, capsys) -> None:
    bid_prices(aws)
    assert run_failing(aws, "--instance-type", "g5.xlarge", *launch_args()) == 1
    expected = "no usable spot offer of g5.xlarge; the usable types are g4dn.xlarge, g6.xlarge"
    assert expected in capsys.readouterr().err
    assert not aws.operations("run-instances")
    assert LEDGER not in aws.objects


def three_zones(aws: FakeAws, scores: tuple[int, int, int] = (8, 9, 9)) -> None:
    """Offers of one price in the zones a, b and c of us-west-2 only, with these scores."""
    aws.prices = {
        "eu-central-1": [],
        "us-east-1": [],
        "us-west-2": [("g6.xlarge", zone, "0.0615") for zone in "abc"],
    }
    aws.scores = {
        zone_id("us-west-2", zone): score for zone, score in zip("abc", scores, strict=True)
    }


def fleets(aws: FakeAws) -> list[dict[str, Any]]:
    return [json.loads(c[c.index("--cli-input-json") + 1]) for c in aws.operations("create-fleet")]


def test_the_offers_of_one_region_and_gpu_go_in_one_fleet_request(aws) -> None:
    three_zones(aws)
    run(aws, *launch_args())
    [fleet] = fleets(aws)
    assert fleet["Type"] == "instant"
    assert fleet["SpotOptions"] == {
        "AllocationStrategy": "price-capacity-optimized",
        "InstanceInterruptionBehavior": "terminate",
    }
    assert fleet["TargetCapacitySpecification"] == {
        "TotalTargetCapacity": 1,
        "DefaultTargetCapacityType": "spot",
    }
    [config] = fleet["LaunchTemplateConfigs"]
    assert [(o["InstanceType"], o["SubnetId"], o["MaxPrice"]) for o in config["Overrides"]] == [
        ("g6.xlarge", f"subnet-us-west-2{zone}", "0.0738") for zone in "bca"
    ]
    [template] = aws.operations("create-launch-template")
    data = json.loads(template[template.index("--cli-input-json") + 1])["LaunchTemplateData"]
    # the spot market is the fleet's: a fleet refuses a template that names one
    assert "InstanceMarketOptions" not in data
    assert base64.b64decode(data["UserData"]).decode().startswith("#!/bin/bash\n")
    # the template is deleted once the request has launched its host
    assert len(aws.operations("delete-launch-template")) == 1
    assert aws.templates == {}


def test_the_ledger_keeps_the_offer_that_aws_chose_in_place_of_the_group(aws, capsys) -> None:
    aws.prices = {
        "eu-central-1": [],
        "us-east-1": [],
        "us-west-2": [("g6.xlarge", "a", "0.1000"), ("g6.xlarge", "b", "0.2000")],
    }
    aws.fleet_pick = 1
    run(aws, *launch_args())
    group, released, chosen = ledger_lines(aws)
    # the group is reserved at its highest max price, then released for the chosen offer's
    assert group["max_price_usd"] == pytest.approx(0.24)
    assert released["settled_usd"] == 0
    assert (chosen["availability_zone"], chosen["spot_price_usd"]) == ("us-west-2b", 0.2)
    [entry] = ledger_entries(aws)
    assert entry == chosen
    assert "cloud-run: AWS chose g6.xlarge in us-west-2b" in capsys.readouterr().out


def test_a_failed_record_of_the_chosen_offer_keeps_the_host_and_the_higher_reservation(
    aws, capsys, monkeypatch
) -> None:
    three_zones(aws)

    def failing(*args: Any) -> None:
        raise CloudError("aws s3api put-object: SlowDown")

    monkeypatch.setattr(cloud_module, "_record_chosen", failing)
    run(aws, *launch_args())
    # the host has its termination schedule and is not terminated
    assert len(aws.operations("create-schedule")) == 1
    assert not aws.operations("terminate-instances")
    [entry] = ledger_entries(aws)
    assert entry["availability_zone"] == "us-west-2b"
    output = capsys.readouterr().out
    assert "the ledger keeps the group's higher reservation: aws s3api put-object" in output
    assert f"launched {INSTANCE}" in output


def test_a_fleet_request_without_capacity_moves_on_to_the_next_group(aws, capsys) -> None:
    aws.no_capacity.add("us-east-1")
    run(aws, *launch_args())
    assert [request["InstanceType"] for request in requests(aws)] == ["g6.xlarge", "g6.xlarge"]
    output = capsys.readouterr().out
    reason = "InsufficientInstanceCapacity: no spot capacity of g6.xlarge"
    assert "launch failed: g6.xlarge in us-east-1a" in output
    assert reason in output
    assert [entry["region"] for entry in ledger_entries(aws)] == ["eu-central-1"]
    assert aws.templates == {}


def test_fleet_groups_join_neighbours_of_one_region_and_gpu() -> None:
    l4_a, l4_b = offer("us-east-1", "a", 0.1), offer("us-east-1", "b", 0.2)
    t4 = offer("us-east-1", "a", 0.05, "g4dn.xlarge")
    other = offer("us-west-2", "a", 0.3)
    assert fleet_groups([l4_a, l4_b, t4, other, l4_a]) == [[l4_a, l4_b], [t4], [other], [l4_a]]


def test_a_plan_lists_offers_of_one_price_by_score_with_the_score_on_each_line(aws) -> None:
    three_zones(aws)
    lines: list[str] = []
    plan = plan_run(parse_options(launch_args()), aws, NOW, lines.append)
    assert [o.zone for o in plan.offers] == ["us-west-2b", "us-west-2c", "us-west-2a"]
    shown = [line for line in lines if line.startswith("  us-west-2")]
    assert [line.split("; ")[1].split(")")[0] for line in shown] == [
        "placement score 9",
        "placement score 9",
        "placement score 8",
    ]
    [scores] = aws.operations("get-spot-placement-scores")
    assert scores[scores.index("--region-names") + 1 : scores.index("--region")] == ["us-west-2"]
    assert not any("no placement scores" in line for line in lines)


def test_a_failed_scores_call_ranks_as_before_and_says_so_once(aws, capsys) -> None:
    three_zones(aws)
    aws.failing.add(("get-spot-placement-scores", "us-west-2"))
    run(aws, *launch_args())
    assert request(aws)["SubnetId"] == "subnet-us-west-2a"
    output = capsys.readouterr().out
    [said] = [line for line in output.splitlines() if "no placement scores" in line]
    assert said.startswith("cloud-run: no placement scores: aws get-spot-placement-scores: ")
    assert "AccessDenied" in said
    assert "  us-west-2       g6.xlarge in us-west-2a (" in output
    assert "no placement score) at 0.0615 USD/h" in output


def test_an_answer_without_a_score_ranks_as_before_and_says_so(aws) -> None:
    three_zones(aws)
    aws.scores = {}
    lines: list[str] = []
    plan = plan_run(parse_options(launch_args()), aws, NOW, lines.append)
    assert [o.zone for o in plan.offers] == ["us-west-2a", "us-west-2b", "us-west-2c"]
    tie_break = "offers of one price go by region, zone and type"
    said = f"cloud-run: no placement scores: AWS gave no score; {tie_break}"
    assert [line for line in lines if "no placement scores" in line] == [said]


@pytest.mark.parametrize("answer", ["not json", "[1, 2]"])
def test_an_answer_that_is_no_json_object_ranks_as_before_and_says_so_once(
    aws, answer: str
) -> None:
    three_zones(aws)
    fake = aws.__call__

    def answering(args: Sequence[str], stdin: str | None = None) -> str:
        return answer if args[1] == "get-spot-placement-scores" else fake(args, stdin)

    lines: list[str] = []
    plan = plan_run(parse_options(launch_args()), answering, NOW, lines.append)
    assert [o.zone for o in plan.offers] == ["us-west-2a", "us-west-2b", "us-west-2c"]
    [said] = [line for line in lines if "no placement scores" in line]
    assert said.endswith("; offers of one price go by region, zone and type")


def test_a_zone_without_a_score_goes_after_the_scored_zones_of_its_price(aws) -> None:
    three_zones(aws)
    del aws.scores[zone_id("us-west-2", "b")]
    plan = plan_run(parse_options(launch_args()), aws, NOW, lambda line: None)
    assert [(o.zone, o.score) for o in plan.offers] == [
        ("us-west-2c", 9),
        ("us-west-2a", 8),
        ("us-west-2b", None),
    ]


@pytest.mark.parametrize(
    ("prices", "expected"),
    [
        ("abc", ["us-west-2b", "us-west-2c"]),
        ("a", ["us-west-2a"]),
    ],
)
def test_a_relaunch_leaves_out_the_reclaimed_offer_unless_it_is_the_only_one(
    aws, prices: str, expected: list[str]
) -> None:
    three_zones(aws, scores=(9, 8, 8))
    aws.prices["us-west-2"] = [("g6.xlarge", zone, "0.0615") for zone in prices]
    lines: list[str] = []
    options = parse_options(launch_args())
    plan = plan_run(options, aws, NOW, lines.append, reclaimed=("us-west-2a", "g6.xlarge"))
    assert [o.zone for o in plan.offers] == expected
    fallback = "cloud-run: only the reclaimed g6.xlarge in us-west-2a is usable: relaunching there"
    left_out = "cloud-run: leaves out g6.xlarge in us-west-2a, which the run was reclaimed from"
    assert (fallback in lines, left_out in lines) == (len(prices) == 1, len(prices) > 1)


def test_a_relaunch_keeps_the_other_types_of_the_reclaimed_zone(aws) -> None:
    # each type of a zone has its own spot capacity: a reclaimed T4 says nothing of the L4 there
    three_zones(aws)
    aws.prices["us-west-2"] = [
        ("g6.xlarge", "a", "0.1000"),
        ("g4dn.xlarge", "a", "0.0600"),
        ("g4dn.xlarge", "b", "0.0600"),
    ]
    options = parse_options(launch_args())
    reclaimed = ("us-west-2a", "g4dn.xlarge")
    plan = plan_run(options, aws, NOW, lambda line: None, reclaimed=reclaimed)
    assert [(o.spec.name, o.zone) for o in plan.offers] == [
        ("g6.xlarge", "us-west-2a"),
        ("g4dn.xlarge", "us-west-2b"),
    ]


def test_a_bid_over_the_run_limit_is_refused_and_writes_nothing(aws, capsys) -> None:
    bid_prices(aws)
    assert run_failing(aws, *bid_args("1.5")) == 1
    error = capsys.readouterr().err
    assert "at 1.5000 USD/h spot max" in error
    assert "per-run limit of 10.00 USD" in error
    assert not aws.operations("run-instances")
    assert LEDGER not in aws.objects


@pytest.mark.parametrize("bid", ["abc", "0", "-1", "nan", "inf", "0.00001", ""])
def test_a_bid_that_is_no_number_above_0_is_refused(aws, bid: str, capsys) -> None:
    assert run_failing(aws, *bid_args(bid)) == 2
    assert BID_REFUSAL in capsys.readouterr().err
    assert aws.calls == []


def test_a_sub_cent_bid_is_rounded_down_to_a_hundredth_of_a_cent(aws) -> None:
    bid_prices(aws)
    assert parse_options(bid_args("0.654321")).max_price == 0.6543
    run(aws, *bid_args("0.654321"))
    assert request(aws)["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"] == "0.6543"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.65, 0.65),
        (0.6543, 0.6543),
        (0.654399, 0.6543),
        (2, 2.0),
        (0, None),
        (-1, None),
        (0.00009, None),
        (float("nan"), None),
        (float("inf"), None),
        (1e308, None),
    ],
)
def test_a_spot_bid_is_a_finite_number_above_0_rounded_down(
    value: float, expected: float | None
) -> None:
    assert spot_bid(value) == expected


def test_the_staging_stack_has_its_own_names(aws) -> None:
    aws.parameters = {
        "/go3d-staging/training/run-limit-usd": "10",
        "/go3d-staging/training/month-limit-usd": "30",
    }
    aws.objects[generation_zero(f"{BUCKET}-staging", 7)] = "model"
    run(aws, "--environment", "staging", *launch_args())
    assert request(aws)["IamInstanceProfile"] == {"Name": "go3d-training-staging"}
    [call] = aws.operations("create-schedule")
    assert "role/go3d-training-terminate-staging" in call[call.index("--target") + 1]
    assert f"s3://{BUCKET}-staging/training/ledger/2026-12.jsonl" in aws.objects


@pytest.mark.parametrize(
    "argv",
    [
        ["--hours", "9", "--", "--size", "7", "--promotions", "1"],
        ["--commit", COMMIT, "--hours", "0", "--", "--size", "7", "--promotions", "1"],
        ["--commit", COMMIT, "--hours", "-1", "--", "--size", "7", "--promotions", "1"],
        ["--commit", COMMIT, "--hours", "nan", "--", "--size", "7", "--promotions", "1"],
        ["--commit", "main", "--hours", "9", "--", "--size", "7", "--promotions", "1"],
        ["--commit", COMMIT, "--hours", "9"],
        ["--commit", COMMIT, "--hours", "9", "--", "--size", "6", "--promotions", "1"],
        ["--bucket", BUCKET, *launch_args()],
        launch_args("9", "--size", "7", "--promotions", "1", "--match-games", "7"),
        launch_args(
            "9", "--size", "7", "--promotions", "1", "--match-games", "10", "--threshold", "10"
        ),
        [
            "--commit",
            COMMIT,
            "--hours",
            "9",
            "--",
            "--size",
            "7",
            "--promotions",
            "1",
            "--bucket",
            BUCKET,
        ],
        [
            "--commit",
            COMMIT,
            "--hours",
            "9",
            "--price-factor",
            "0.9",
            "--",
            "--size",
            "7",
            "--promotions",
            "1",
        ],
    ],
)
def test_bad_options_print_the_usage_and_launch_nothing(aws, argv: list[str], capsys) -> None:
    assert run_failing(aws, *argv) == 2
    assert "usage:" in capsys.readouterr().err
    assert aws.calls == []


# runs of an Auto Scaling group


GROUP = f"go3d-training-{RUN_ID}"


def group_args(relaunches: int = 3, *loop: str) -> list[str]:
    return ["--relaunches", str(relaunches), *launch_args("9", *loop)]


def paris(aws: FakeAws) -> None:
    """L4 offers of two types and two zones, and a dearer T4, all in eu-central-1."""
    aws.types = [*TYPES, gpu_type("g6.2xlarge", vcpus=8, memory_mib=32768)]
    aws.prices = {
        "eu-central-1": [
            ("g6.xlarge", "a", "0.1100"),
            ("g6.xlarge", "b", "0.1200"),
            ("g6.2xlarge", "b", "0.1500"),
            ("g4dn.xlarge", "c", "0.0700"),
        ],
        "us-east-1": [],
        "us-west-2": [],
    }


def option_of(call: list[str], name: str) -> str:
    return call[call.index(name) + 1]


def group_requests(aws: FakeAws) -> list[dict[str, Any]]:
    calls = aws.operations("create-auto-scaling-group")
    return [json.loads(option_of(call, "--cli-input-json")) for call in calls]


def test_a_launch_with_relaunches_creates_a_group_of_one_host(aws, capsys) -> None:
    paris(aws)
    run(aws, *group_args())
    [sent] = group_requests(aws)
    assert sent["AutoScalingGroupName"] == GROUP
    assert (sent["MinSize"], sent["MaxSize"], sent["DesiredCapacity"]) == (0, 1, 0)
    # off by default: it would start the next host before the reclaimed one is gone
    assert "CapacityRebalance" not in sent
    policy = sent["MixedInstancesPolicy"]
    assert policy["InstancesDistribution"] == {
        "OnDemandBaseCapacity": 0,
        "OnDemandPercentageAboveBaseCapacity": 0,
        "SpotAllocationStrategy": "price-capacity-optimized",
        "SpotMaxPrice": "0.1800",
    }
    # the L4 offers only: AWS would take the T4, which is cheaper by the hour and not by the game
    types = [each["InstanceType"] for each in policy["LaunchTemplate"]["Overrides"]]
    assert types == ["g6.xlarge", "g6.2xlarge"]
    subnets = sent["VPCZoneIdentifier"].split(",")
    assert subnets == ["subnet-eu-central-1a", "subnet-eu-central-1b"]
    tags = {tag["Key"]: tag for tag in sent["Tags"]}
    assert tags[RUN_TAG]["Value"] == RUN_ID
    assert tags[RUN_TAG]["ResourceType"] == "auto-scaling-group"
    [entry] = ledger_entries(aws)
    assert (entry["group"], entry["max_price_usd"]) == (GROUP, 0.18)
    assert entry["reserved_usd"] == pytest.approx((9 + GRACE_HOURS) * (0.18 + OVERHEAD), abs=1e-4)
    assert (entry["instance_type"], entry["availability_zone"]) == (None, None)
    # the bid is the one made from the price, not one that the operator gave
    assert runs.given_bid(entry) is None
    assert not requests(aws)
    # the hosts that the group starts later need the template
    [template] = aws.templates.values()
    script = base64.b64decode(template["UserData"]).decode()
    assert f"GROUP={GROUP}\nMAX_HOSTS=4\n" in script
    assert "InstanceMarketOptions" not in template
    assert f"launched the group {GROUP} in eu-central-1" in capsys.readouterr().out


def test_a_group_gets_its_host_only_after_its_ends_are_set(aws) -> None:
    run(aws, *group_args())
    steps = (
        "put-object",
        "create-launch-template",
        "create-auto-scaling-group",
        "suspend-processes",
        "create-schedule",
        "put-scheduled-update-group-action",
        "set-desired-capacity",
    )
    assert [call[1] for call in aws.calls if call[1] in steps] == list(steps)
    [call] = aws.operations("set-desired-capacity")
    assert (option_of(call, "--desired-capacity"), option_of(call, "--region")) == (
        "1",
        "us-east-1",
    )


def test_the_ends_of_a_group(aws) -> None:
    run(aws, *group_args())
    [schedule] = aws.operations("create-schedule")
    assert option_of(schedule, "--schedule-expression") == "at(2026-12-09T21:10:00)"
    target = json.loads(option_of(schedule, "--target"))
    assert target["Arn"] == "arn:aws:scheduler:::aws-sdk:autoscaling:deleteAutoScalingGroup"
    assert target["RoleArn"] == f"arn:aws:iam::{ACCOUNT}:role/go3d-training-terminate"
    assert json.loads(target["Input"]) == {"AutoScalingGroupName": GROUP, "ForceDelete": True}
    [action] = aws.operations("put-scheduled-update-group-action")
    assert option_of(action, "--start-time") == "2026-12-09T21:00:00Z"
    sizes = ("--min-size", "--max-size", "--desired-capacity")
    assert [option_of(action, size) for size in sizes] == ["0", "0", "0"]
    [suspended] = aws.operations("suspend-processes")
    assert option_of(suspended, "--scaling-processes") == "AZRebalance"


@pytest.mark.parametrize(
    "step",
    [
        "create-launch-template",
        "create-auto-scaling-group",
        "suspend-processes",
        "create-schedule",
        "put-scheduled-update-group-action",
        "set-desired-capacity",
    ],
)
def test_a_group_whose_launch_fails_leaves_nothing(aws, capsys, step: str) -> None:
    aws.failing.add((step, "us-east-1"))
    assert run_failing(aws, *group_args()) == 1
    assert step in capsys.readouterr().err
    assert aws.scaling_groups.get("us-east-1", []) == []
    assert aws.templates == {}
    assert month_cost(aws.objects[LEDGER]).usd == 0


def test_an_interrupted_launch_of_a_group_deletes_it(aws) -> None:
    aws.raising["create-schedule", "us-east-1"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        run(aws, *group_args())
    assert aws.scaling_groups["us-east-1"] == []
    assert month_cost(aws.objects[LEDGER]).usd == 0


def test_a_failed_deletion_is_named(aws, capsys) -> None:
    aws.failing |= {("create-schedule", "us-east-1"), ("delete-auto-scaling-group", "us-east-1")}
    assert run_failing(aws, *group_args()) == 1
    assert f"delete the group {GROUP} in us-east-1 by hand" in capsys.readouterr().err
    assert month_cost(aws.objects[LEDGER]).usd > 0


def test_a_group_run_has_a_target_generation(aws) -> None:
    for generation in range(11):
        aws.objects[f"s3://{BUCKET}/7/{generation}/model.onnx"] = "model"
    run(aws, *group_args(3, "--size", "7", "--promotions", "5"))
    [entry] = ledger_entries(aws)
    target = ["--size", "7", "--promotions", "5", "--until-generation", "15"]
    assert entry["loop_args"] == target
    [template] = aws.templates.values()
    script = base64.b64decode(template["UserData"]).decode()
    assert f"set -- {' '.join(target)} --bucket {BUCKET}\n" in script


def test_a_promoted_generation_that_is_not_published_yet_counts_for_the_target(aws) -> None:
    aws.objects[f"s3://{BUCKET}/training/state/7/models/1/model.onnx"] = "model"
    aws.objects[f"s3://{BUCKET}/training/state/7/models/candidates/2/model.onnx"] = "model"
    run(aws, *group_args())
    assert ledger_entries(aws)[0]["loop_args"][-2:] == ["--until-generation", "2"]


def test_a_given_target_generation_is_kept(aws) -> None:
    run(aws, *group_args(1, "--size", "7", "--promotions", "9", "--until-generation", "4"))
    assert ledger_entries(aws)[0]["loop_args"][-2:] == ["--until-generation", "4"]


def scaling_group(run_id: str, desired: int = 1, **changes: Any) -> dict[str, Any]:
    return {
        "AutoScalingGroupName": f"go3d-training-{run_id}",
        "DesiredCapacity": desired,
        "Instances": [],
        "Tags": [{"Key": RUN_TAG, "Value": run_id}],
        **changes,
    }


def test_a_waiting_group_holds_its_size(aws, capsys) -> None:
    aws.scaling_groups["us-west-2"] = [scaling_group("20261209T110000Z-7-be4b25e")]
    assert run_failing(aws, *launch_args()) == 1
    assert "run 20261209T110000Z-7-be4b25e) is waiting" in capsys.readouterr().err
    aws.scaling_groups["us-west-2"] = [scaling_group("20261209T110000Z-5-be4b25e")]
    run(aws, *launch_args())
    assert len(requests(aws)) == 1


@pytest.mark.parametrize("changes", [{"desired": 0}, {"Status": "Delete in progress"}])
def test_a_group_that_starts_no_more_hosts_holds_no_size(aws, changes: dict[str, Any]) -> None:
    aws.scaling_groups["us-west-2"] = [scaling_group("20261209T110000Z-7-be4b25e", **changes)]
    run(aws, *launch_args())
    assert len(requests(aws)) == 1


def test_a_launch_without_relaunches_is_one_fleet_host(aws) -> None:
    run(aws, *launch_args())
    scaling = {call[1] for call in aws.calls if call[0] == "autoscaling"}
    assert scaling == {"describe-auto-scaling-groups"}
    assert "GROUP=''\nMAX_HOSTS=1\n" in request(aws)["UserData"]


# the user data and the bootstrap script


def settings(deadline: int, bucket: str = BUCKET, status: str | None = None) -> HostSettings:
    return HostSettings(
        bucket=bucket,
        bucket_region="eu-central-1",
        run_id="20261209T120000Z-5-be4b25e",
        commit=COMMIT,
        repository="https://github.com/lene/go-3.git",
        deadline=deadline,
        size=5,
        status_bucket=status,
    )


def test_user_data_arms_the_deadline_before_anything_else() -> None:
    script = user_data(settings(1), ["--size", "5", "--promotions", "1", "--bucket", BUCKET])
    lines = script.splitlines()
    deadline = next(i for i, line in enumerate(lines) if "shutdown " in line)
    # before it only comments, settings and the computation of the deadline
    assert all(not line or re.match(r"#|set -- |[A-Za-z_]+=", line) for line in lines[:deadline])
    assert lines[deadline].startswith("if ! shutdown -P")
    assert script.startswith("#!/bin/bash\n")
    assert script.count("#!/bin/bash") == 1


def test_user_data_leaves_out_the_comments_of_the_bootstrap() -> None:
    script = user_data(settings(1, status="go3d-status-1a2b3c4d"), ["--size", "5"])
    comments = [line for line in script.splitlines() if line.lstrip().startswith("#")]
    assert comments == [
        "#!/bin/bash",
        "# settings of run 20261209T120000Z-5-be4b25e, written by cloud-run",
    ]
    assert "STATUS_BUCKET=go3d-status-1a2b3c4d\n" in script
    assert "STATUS_BUCKET=''\n" in user_data(settings(1), ["--size", "5"])


def test_a_launch_passes_the_status_bucket_of_the_stack_to_the_host(aws) -> None:
    aws.parameters["/go3d/training/status-bucket"] = "go3d-status-1a2b3c4d"
    run(aws, *launch_args("9"))
    assert "STATUS_BUCKET=go3d-status-1a2b3c4d\n" in request(aws)["UserData"]


def test_a_stack_without_a_status_bucket_launches_a_host_without_status(aws) -> None:
    run(aws, *launch_args("9"))
    assert "STATUS_BUCKET=''\n" in request(aws)["UserData"]


def test_a_status_bucket_that_cannot_be_read_launches_a_host_without_status(aws, capsys) -> None:
    calls = aws.__call__

    def limits_only(args, stdin=None):
        if "/go3d/training/status-bucket" in args:
            raise CloudError("aws ssm get-parameters: AccessDenied")
        return calls(args, stdin)

    main(launch_args("9"), aws_factory=lambda profile: limits_only, clock=lambda: NOW)
    assert "STATUS_BUCKET=''\n" in request(aws)["UserData"]
    assert "the host writes no public status: aws ssm get-parameters: AccessDenied" in (
        capsys.readouterr().out
    )


def test_user_data_quotes_the_settings() -> None:
    script = user_data(settings(1, bucket="b; rm -rf /"), ["--size", "5", "--note", "a b"])
    assert "BUCKET='b; rm -rf /'\n" in script
    assert "set -- --size 5 --note 'a b'\n" in script


IMDS = "http://imds.test"
STATE = f"s3://{BUCKET}/training/state/5"
STUBS = {
    # every stub logs its call; git, uv, aws and curl act as far as the script needs; the loop of
    # the clone has --log unless FAKE_OLD_LOOP, and with FAKE_NEW_LOOP also --engine and the
    # status writer; the first FAKE_CLONE_FAILS clones fail, leaving a partial checkout
    "git": 'clones=$(grep -c "^git clone" "$CALLS");'
    ' if [ "$1" = clone ] && [ "$clones" -le "${FAKE_CLONE_FAILS:-0}" ]; then'
    ' mkdir -p "$4/partial"; echo "error: RPC failed; HTTP 503" >&2; exit 128; fi;'
    ' if [ "$1" = clone ]; then mkdir -p "$4/project" "$4/training/go3d_training";'
    ' echo sbt.version=1.13.1 > "$4/project/build.properties";'
    ' [ -n "${FAKE_OLD_LOOP:-}" ] || echo \'"--log",\' > "$4/training/go3d_training/loop.py";'
    ' code="$4/training/go3d_training"; if [ -n "${FAKE_NEW_LOOP:-}" ]; then'
    ' echo \'"--engine", "--host-syncs-state",\' >> "$code/loop.py";'
    ' touch "$code/status.py"; fi; fi',
    # the build of the engine stages its launcher, unless it fails with FAKE_SBT_EXIT
    "sbt": 'launcher=engine/target/universal/stage/bin; [ -z "${FAKE_SBT_EXIT:-}" ] ||'
    ' exit "$FAKE_SBT_EXIT"; mkdir -p "$launcher"; touch "$launcher/go-3d-engine";'
    ' chmod +x "$launcher/go-3d-engine"',
    # the GPU's load with FAKE_GPU (nvidia-smi's CSV), else no GPU
    "nvidia-smi": 'case "$*" in *utilization*) [ -z "${FAKE_GPU:-}" ] || echo "$FAKE_GPU" ;; esac',
    # with FAKE_ENGINE_CACHED, unpacking the bucket's copy of the engine stages its launcher
    "tar": 'if [ "$1" = -x ] && [ "$2" = -C ] && [ -n "${FAKE_ENGINE_CACHED:-}" ]; then'
    ' mkdir -p "$3/stage/bin"; touch "$3/stage/bin/go-3d-engine";'
    ' chmod +x "$3/stage/bin/go-3d-engine"; fi',
    # the status writer prints a status, or fails with FAKE_STATUS_WRITER_EXIT;
    # FAKE_LOOP_DEAF: the loop and the process under it ignore TERM
    "uv": 'if [ "$1" = run ] && [ "$3" = python ]; then echo \'{"size": 5}\';'
    ' exit "${FAKE_STATUS_WRITER_EXIT:-0}"; fi;'
    ' if [ "$1" = run ]; then if [ -n "${FAKE_LOOP_DEAF:-}" ]; then trap "" TERM;'
    " else trap 'kill \"$s\"; exit 143' TERM; fi;"
    # FAKE_LOOP_LATE: the loop starts the process under it only after a second
    ' [ -z "${FAKE_LOOP_LATE:-}" ] || sleep 1;'
    ' sleep "${FAKE_LOOP_SECONDS:-0}" & s=$!; wait "$s"; exit "${FAKE_LOOP_EXIT:-0}"; fi',
    "ldconfig": 'if [ -z "${FAKE_NO_CUDNN:-}" ]; then echo libcudnn.so.9; fi',
    "dpkg": 'exit "${FAKE_DPKG_EXIT:-0}"',
    "shutdown": 'exit "${FAKE_SHUTDOWN_EXIT:-0}"',
    # the pushes fail with FAKE_PUSH_EXIT, the pulls of the state with FAKE_PULL_EXIT; the pulls
    # of the match logs write those of FAKE_*_LOG; the pull of the published generations creates
    # those of FAKE_PUBLISHED; the stop marker is there once the file FAKE_STOP_MARKER exists
    # the writes of the status fail with FAKE_STATUS_EXIT
    "aws": 'case "$*" in "s3 sync --delete "*) exit "${FAKE_PUSH_EXIT:-0}" ;;'
    ' "s3 cp "*"--content-type "*) exit "${FAKE_STATUS_EXIT:-0}" ;;'
    # the log of the run's earlier hosts is FAKE_EARLIER_LOG, which FAKE_EARLIER_EXIT cannot read
    # and this host is number FAKE_HOSTS of the run; as the real CLI, a paginated call has no count
    ' "s3api list-objects-v2 "*) case "$*" in *--no-paginate*) ;; *) echo None; exit ;; esac;'
    ' case "$*" in *"/hosts/ "*) echo "${FAKE_HOSTS:-1}"; exit ;; esac;'
    ' [ -z "${FAKE_EARLIER_EXIT:-}" ] || exit "$FAKE_EARLIER_EXIT";'
    ' if [ -n "${FAKE_EARLIER_LOG:-}" ]; then echo 1; else echo 0; fi; exit ;;'
    ' "s3 cp "*"/earlier.log") [ -n "${FAKE_EARLIER_LOG:-}" ] || exit 1;'
    ' printf %s "$FAKE_EARLIER_LOG" > "${@: -1}"; exit ;;'
    ' "autoscaling "*) exit "${FAKE_END_GROUP_EXIT:-0}" ;;'
    ' "s3api head-object "*) [ -e "${FAKE_STOP_MARKER:-/nonexistent}" ] || exit 254;'
    " echo 2026-12-14T10:00:00+00:00; exit ;;"
    ' "s3 sync "*) [ -z "${FAKE_PULL_EXIT:-}" ] || exit "$FAKE_PULL_EXIT" ;; esac;'
    ' case "$*" in'
    ' "s3 cp --recursive "*) for g in ${FAKE_PUBLISHED:-}; do mkdir -p "${@: -1}$g"; done;'
    ' [ -z "${FAKE_PUBLISHED_LOG:-}" ] || { mkdir -p "${@: -1}";'
    ' printf %s "$FAKE_PUBLISHED_LOG" > "${@: -1}matches.jsonl"; } ;;'
    ' "s3 sync "*"--include matches.jsonl "*) [ -z "${FAKE_STATE_LOG:-}" ] ||'
    ' { mkdir -p "${@: -1}"; printf %s "$FAKE_STATE_LOG" > "${@: -1}matches.jsonl"; } ;; esac',
    # the metadata service: a token, and the spot notice in the file FAKE_SPOT_NOTICE once it
    # exists, else 404; FAKE_IMDS_DOWN: no answer
    "curl": 'case "$*" in *"$GO3D_IMDS"/*) [ -z "${FAKE_IMDS_DOWN:-}" ] || exit 28 ;; esac;'
    ' case "$*" in *"$GO3D_IMDS/latest/api/token") echo token ;;'
    ' *"$GO3D_IMDS/latest/meta-data/instance-id") echo i-0abc ;;'
    ' *"$GO3D_IMDS/latest/meta-data/placement/region") echo eu-west-3 ;;'
    ' *"$GO3D_IMDS/latest/meta-data/spot/instance-action")'
    ' cat "${FAKE_SPOT_NOTICE:-/nonexistent}" 2>/dev/null || exit 22 ;; esac',
}
STUBBED = ("apt-get", "poweroff")


@pytest.fixture
def host(tmp_path: Path) -> Path:
    return stubbed_host(tmp_path)


def stubbed_host(tmp_path: Path) -> Path:
    """A directory with stubs of the commands that the bootstrap script calls."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name in (*STUBBED, *STUBS):
        stub = stubs / name
        stub.write_text(
            f'#!/bin/bash\necho "{name}${{*:+ $*}}" >> "$CALLS"\n{STUBS.get(name, "")}\n'
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return tmp_path


def start_bootstrap(
    host: Path, deadline: int, status: str | None = None, max_hosts: int = 0, **env: str
) -> subprocess.Popen[bytes]:
    """Start the user data on the stubbed host, with the status bucket `status` if given, and as
    a host of a group if the run may have `max_hosts`."""
    script = host / "user-data"
    loop_args = ["--size", "5", "--promotions", "1"]
    given = settings(deadline, status=status)
    if max_hosts:
        given = replace(given, group="go3d-training-x", max_hosts=max_hosts)
    script.write_text(user_data(given, loop_args))
    environment = {
        "PATH": f"{host / 'stubs'}:/usr/bin:/bin",
        "HOME": str(host),
        "CALLS": str(host / "calls"),
        "GO3D_WORK": str(host / "work"),
        "GO3D_LOG": str(host / "log" / "training.log"),
        "GO3D_CUDA_LIBRARIES": str(host / "cuda"),
        "GO3D_IMDS": IMDS,
        **env,
    }
    return subprocess.Popen(["bash", str(script)], env=environment)


def outcome(host: Path) -> tuple[list[str], str]:
    """The calls of the stubbed host and its log."""
    log = host / "log" / "training.log"
    return (host / "calls").read_text().splitlines(), log.read_text() if log.is_file() else ""


def bootstrap(
    host: Path, deadline: int, status: str | None = None, max_hosts: int = 0, **env: str
) -> tuple[list[str], str]:
    """Run the user data on the stubbed host; return the calls and the log."""
    start_bootstrap(host, deadline, status, max_hosts, **env).wait(timeout=60)
    return outcome(host)


def uploads(calls: list[str]) -> list[str]:
    return [call for call in calls if call.startswith("aws s3 cp --only-show-errors")]


def pushes(calls: list[str]) -> list[str]:
    return [call for call in calls if call.startswith("aws s3 sync --delete")]


def in_an_hour() -> int:
    return int(time.time()) + 3600


def wait_for_the_loop(host: Path) -> None:
    """Wait until the stubbed host runs the loop."""
    log = host / "log" / "training.log"
    started = time.monotonic()
    while not (
        log.is_file() and log.read_text().rstrip().endswith("go3d-training: promotion-loop")
    ):
        assert time.monotonic() - started < 60, "the loop did not start"
        time.sleep(0.1)


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_runs_the_loop_uploads_the_log_and_powers_off(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour())
    assert calls[0] in ("shutdown -P +59", "shutdown -P +60")
    # the loop writes its run log to the host's log
    host_log = host / "log" / "training.log"
    loop = f"uv run --no-sync promotion-loop --size 5 --promotions 1 --log {host_log}"
    assert loop in calls
    assert any(
        call.startswith("aws s3 cp --recursive") and f"s3://{BUCKET}/5/" in call for call in calls
    )
    assert calls[-2].startswith("aws s3 cp --only-show-errors --region eu-central-1")
    assert calls[-2].endswith(f"s3://{BUCKET}/training/logs/20261209T120000Z-5-be4b25e.log")
    assert calls[-1] == "poweroff"
    assert "promotion-loop took" in log
    assert log.rstrip().endswith("done: promotion-loop finished")


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_passes_no_log_to_a_loop_without_it(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_OLD_LOOP="1")
    assert "uv run --no-sync promotion-loop --size 5 --promotions 1" in calls
    assert log.rstrip().endswith("done: promotion-loop finished")


STATUS_BUCKET = "go3d-status-1a2b3c4d"
LAUNCHER = "engine/target/universal/stage/bin/go-3d-engine"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_builds_the_engine_once_and_the_loop_runs_it_without_sbt(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_NEW_LOOP="1")
    work = host / "work" / "go-3"
    [build] = [call for call in calls if call.startswith("sbt")]
    assert build == "sbt -batch -Dsbt.log.noformat=true engine/stage"
    # after the pull of the state, before the loop
    pulled = max(i for i, call in enumerate(calls) if call.startswith("aws s3 sync --only"))
    assert pulled < calls.index(build) < calls.index("uv sync --locked --no-build")
    host_log = host / "log" / "training.log"
    loop = "uv run --no-sync promotion-loop --size 5 --promotions 1"
    # the host pulls and pushes the state itself, so the loop does not
    assert f"{loop} --log {host_log} --engine {work / LAUNCHER} --host-syncs-state" in calls
    assert "building the engine took" in log


def engine_copies(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("aws s3 cp --region") and "/training/engine/" in c]


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_keeps_the_engine_it_built_in_the_bucket(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_NEW_LOOP="1")
    uri = f"s3://{BUCKET}/training/engine/{COMMIT}.tar"
    fetch, keep = engine_copies(calls)
    assert fetch.endswith(f"--only-show-errors {uri} -")
    assert keep.endswith(f"--only-show-errors - {uri}")
    build = "sbt -batch -Dsbt.log.noformat=true engine/stage"
    assert calls.index(fetch) < calls.index(build) < calls.index(keep)
    assert f"tar -c -C {host / 'work' / 'go-3' / 'engine/target/universal'} stage" in calls
    assert "came from" not in log


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_takes_the_engine_of_the_commit_from_the_bucket(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_NEW_LOOP="1", FAKE_ENGINE_CACHED="1")
    assert not any(call.startswith("sbt") for call in calls)
    [fetch] = engine_copies(calls)
    assert fetch.endswith(f"training/engine/{COMMIT}.tar -")
    work = host / "work" / "go-3"
    assert any(f"--engine {work / LAUNCHER}" in call for call in calls)
    assert f"the engine of {COMMIT} came from s3://{BUCKET}/training/engine/{COMMIT}.tar" in log
    assert log.rstrip().endswith("done: promotion-loop finished")


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_ends_when_the_engine_cannot_be_built(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_NEW_LOOP="1", FAKE_SBT_EXIT="1")
    assert "failed: building the engine, exit code 1" in log
    assert not any(call.startswith("uv run --no-sync promotion-loop") for call in calls)
    assert calls[-1] == "poweroff"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_of_an_older_commit_runs_sbt_per_step_and_writes_no_status(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), STATUS_BUCKET)
    assert not any(call.startswith("sbt") for call in calls)
    assert not any(
        option in call
        for call in calls
        for option in ("--engine", "--host-syncs-state", "go3d_training.status")
    )
    assert not any(STATUS_BUCKET in call for call in calls)
    assert log.rstrip().endswith("done: promotion-loop finished")


def status_writes(calls: list[str]) -> list[str]:
    return [call for call in calls if f"s3://{STATUS_BUCKET}/" in call]


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_writes_the_status_with_every_upload_of_the_log(host: Path) -> None:
    calls, _ = bootstrap(
        host,
        in_an_hour(),
        STATUS_BUCKET,
        FAKE_NEW_LOOP="1",
        FAKE_LOOP_SECONDS="6",
        GO3D_WATCH_SECONDS="1",
        GO3D_UPLOAD_TICKS="2",
    )
    work, log = host / "work", host / "log" / "training.log"
    writer = (
        f"uv run --no-sync python -m go3d_training.status host --size 5 --log {log} "
        f"--match-log {work / 'go-3' / 'models' / '5' / 'matches.jsonl'} --started "
    )
    assert any(call.startswith(writer) for call in calls)
    write = (
        "aws s3 cp --only-show-errors --region eu-central-1 --content-type application/json "
        f"--cache-control no-cache {work / 'status.json'} s3://{STATUS_BUCKET}/status/5.json"
    )
    writes = status_writes(calls)
    assert set(writes) == {write}
    assert len(writes) >= 2
    # the last write follows the last upload of the log, before the power-off
    assert calls[-4].endswith("training/logs/20261209T120000Z-5-be4b25e.log")
    assert calls[-3].startswith(writer)
    assert calls[-2:] == [write, "poweroff"]
    assert (work / "status.json").read_text() == '{"size": 5}\n'


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
@pytest.mark.parametrize("failure", ["FAKE_STATUS_EXIT", "FAKE_STATUS_WRITER_EXIT"])
def test_bootstrap_goes_on_when_the_status_cannot_be_written(host: Path, failure: str) -> None:
    calls, log = bootstrap(host, in_an_hour(), STATUS_BUCKET, FAKE_NEW_LOOP="1", **{failure: "1"})
    # the status follows the last upload of the log, so the host's last line goes up before it
    done, failed = log.rstrip().splitlines()[-2:]
    assert done.endswith("go3d-training: done: promotion-loop finished")
    assert failed.endswith("go3d-training: the status of size 5 could not be written")
    assert calls[-1] == "poweroff"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
@pytest.mark.parametrize("cause", ["spot", "stop"])
def test_bootstrap_writes_no_status_on_the_way_to_an_interruption(host: Path, cause: str) -> None:
    trigger = host / cause
    environment = (
        {"FAKE_SPOT_NOTICE": str(trigger)}
        if cause == "spot"
        else {"FAKE_STOP_MARKER": str(trigger)}
    )
    process = start_bootstrap(
        host,
        in_an_hour(),
        STATUS_BUCKET,
        FAKE_NEW_LOOP="1",
        FAKE_LOOP_SECONDS="120",
        GO3D_WATCH_SECONDS="1",
        GO3D_STOP_TICKS="1",
        **environment,
    )
    wait_for_the_loop(host)
    trigger.write_text('{"action": "terminate", "time": "2026-12-10T10:02:00Z"}')
    process.wait(timeout=60)
    calls, _ = outcome(host)
    # the log goes up at once, and the status only at the end, after the last upload
    writes = [i for i, call in enumerate(calls) if call.startswith("uv run --no-sync python")]
    log_uploads = [i for i, call in enumerate(calls) if call.endswith(".log")]
    assert len(log_uploads) >= 2
    assert len(writes) == 1
    assert writes[0] > log_uploads[-1]
    assert calls[-1] == "poweroff"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_without_a_status_bucket_writes_no_status(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_NEW_LOOP="1")
    assert not any("go3d_training.status" in call for call in calls)
    assert "status" not in log


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_logs_no_gpu_lines_of_its_own(host: Path) -> None:
    # the loop puts the GPU's load on its own lines (gpu.py); the host samples none
    calls, log = bootstrap(
        host,
        in_an_hour(),
        FAKE_GPU="37, 1234, 15360",
        FAKE_LOOP_SECONDS="3",
        GO3D_WATCH_SECONDS="1",
        GO3D_STOP_TICKS="1",
    )
    assert " gpu: " not in log
    assert not any("utilization" in call for call in calls)
    assert log.rstrip().endswith("done: promotion-loop finished")


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_names_a_failed_step_and_powers_off(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_LOOP_EXIT="1")
    assert log.rstrip().endswith("failed: promotion-loop, exit code 1")
    assert calls[-2].startswith("aws s3 cp --only-show-errors")
    assert calls[-1] == "poweroff"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_does_not_start_after_the_deadline(host: Path) -> None:
    calls, log = bootstrap(host, int(time.time()) - 5)
    assert calls[0] == "shutdown -P +0"
    assert "deadline: it passed before the run started" in log
    assert not any(call.startswith(("git", "uv")) for call in calls)
    assert calls[-1] == "poweroff"


# the hosts of a group


END_GROUP = (
    "aws autoscaling terminate-instance-in-auto-scaling-group --region eu-west-3 "
    "--instance-id i-0abc --should-decrement-desired-capacity"
)
FIRST_HOST = (
    "2026-12-09T12:03:00Z go3d-training: run 20261209T120000Z-5-be4b25e of commit be4b25e, x\n"
    "2026-12-09T12:03:00Z go3d-training: cloning x\n"
)


def test_the_user_data_of_a_group_host_fits() -> None:
    given = replace(
        settings(1_800_000_000, status="go3d-status-192477613230-eu-central-1"),
        bucket="go3d-models-192477613230-eu-central-1",
        group="go3d-training-staging-20261209T120000Z-11-be4b25e",
        max_hosts=21,
    )
    actions = option_parser()._actions
    every_option = [text for a in actions for text in (a.option_strings[0], "x" * 20)]
    script = user_data(given, every_option)
    assert "GROUP=go3d-training-staging-20261209T120000Z-11-be4b25e\nMAX_HOSTS=21\n" in script
    assert "GROUP=''\nMAX_HOSTS=1\n" in user_data(settings(1), [])


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_a_host_without_a_group_never_calls_auto_scaling(host: Path) -> None:
    calls, _ = bootstrap(host, in_an_hour(), FAKE_EARLIER_LOG=FIRST_HOST)
    assert not any("autoscaling" in call or "list-objects" in call for call in calls)


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_a_host_continues_the_log_of_the_one_before(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), max_hosts=3, FAKE_EARLIER_LOG=FIRST_HOST)
    assert log.startswith(FIRST_HOST)
    assert log.count(" go3d-training: run ") == 2
    # the start goes up at once, so that a host reclaimed early counts
    assert calls.index(uploads(calls)[1]) < next(
        i for i, call in enumerate(calls) if call.startswith("apt-get")
    )
    assert log.rstrip().endswith("done: promotion-loop finished")


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
@pytest.mark.parametrize(
    ("env", "end"),
    [
        ({}, "done: promotion-loop finished"),
        ({"FAKE_LOOP_EXIT": "1"}, "failed: promotion-loop, exit code 1"),
        (
            {"FAKE_LOOP_SECONDS": "60", "GO3D_STOP_TICKS": "1", "GO3D_WATCH_SECONDS": "1"},
            "stopped: the stop marker",
        ),
    ],
)
def test_a_finished_run_ends_its_group(host: Path, env: dict[str, str], end: str) -> None:
    if "GO3D_STOP_TICKS" in env:
        env = {**env, "FAKE_STOP_MARKER": str(host / "stubs")}
    calls, log = bootstrap(host, in_an_hour(), max_hosts=2, **env)
    assert end in log.splitlines()[-1]
    assert calls.index(END_GROUP) > calls.index(uploads(calls)[-1])
    assert calls[-2:] == [END_GROUP, "poweroff"]


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_a_reclaimed_host_leaves_its_group(host: Path) -> None:
    notice = host / "spot-notice"
    notice.write_text('{"action": "terminate", "time": "2026-12-10T10:02:00Z"}')
    env = {"FAKE_LOOP_SECONDS": "60", "GO3D_WATCH_SECONDS": "1", "FAKE_SPOT_NOTICE": str(notice)}
    calls, log = bootstrap(host, in_an_hour(), max_hosts=2, **env)
    assert "interrupted:" in log.splitlines()[-1]
    assert END_GROUP not in calls
    assert calls[-1] == "poweroff"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_a_host_at_its_deadline_ends_its_group(host: Path) -> None:
    calls, log = bootstrap(host, int(time.time()) + 30, max_hosts=2)
    assert "deadline: it passed before the run started" in log
    assert calls[-2:] == [END_GROUP, "poweroff"]


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_a_host_stopped_by_its_deadline_ends_its_group(host: Path) -> None:
    process = start_bootstrap(
        host, int(time.time()) + 62, max_hosts=2, FAKE_LOOP_SECONDS="60", GO3D_WATCH_SECONDS="60"
    )
    wait_for_the_loop(host)
    time.sleep(3)
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=30)
    calls, log = outcome(host)
    assert "interrupted:" in log
    assert calls[-2:] == [END_GROUP, "poweroff"]


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
@pytest.mark.parametrize(
    "end", ["done: x", "failed: x", "stopped: x", "deadline: it passed before the run started"]
)
def test_a_host_of_a_run_that_is_over_ends_the_group_and_trains_nothing(
    host: Path, end: str
) -> None:
    earlier = f"{FIRST_HOST}2026-12-09T13:00:00Z go3d-training: {end}\n"
    calls, _ = bootstrap(host, in_an_hour(), max_hosts=3, FAKE_EARLIER_LOG=earlier)
    assert calls[-2:] == [END_GROUP, "poweroff"]
    assert not any(call.startswith(("git", "apt-get")) for call in calls)
    # the log stays as the run left it
    assert not any(call.endswith("20261209T120000Z-5-be4b25e.log") for call in uploads(calls))


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_the_host_after_the_last_allowed_one_ends_the_group(host: Path) -> None:
    env = {"FAKE_EARLIER_LOG": FIRST_HOST, "FAKE_HOSTS": "3"}
    calls, log = bootstrap(host, in_an_hour(), max_hosts=2, **env)
    # each host leaves an object of its own, also one that never writes to the log
    own = "/training/logs/20261209T120000Z-5-be4b25e/hosts/i-0abc"
    assert any(call.startswith("aws s3 cp") and call.endswith(own) for call in calls)
    assert log.rstrip().endswith("stopped: the run has used its 2 hosts")
    assert uploads(calls)[-1].endswith("20261209T120000Z-5-be4b25e.log")
    assert calls[-2:] == [END_GROUP, "poweroff"]
    assert not any(call.startswith("git") for call in calls)


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_an_earlier_log_that_cannot_be_read_trains_nothing(host: Path) -> None:
    calls, _ = bootstrap(
        host, in_an_hour(), max_hosts=2, FAKE_EARLIER_EXIT="255", GO3D_CLONE_RETRY_SECONDS="0"
    )
    assert sum(".log --query" in call for call in calls) == 3
    assert calls[-1] == "poweroff"
    assert END_GROUP not in calls
    assert not any(call.startswith("git") for call in calls)


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_hosts_that_cannot_read_the_log_do_not_go_on_for_ever(host: Path) -> None:
    env = {"FAKE_EARLIER_EXIT": "255", "GO3D_CLONE_RETRY_SECONDS": "0", "FAKE_HOSTS": "2"}
    calls, _ = bootstrap(host, in_an_hour(), max_hosts=2, **env)
    assert calls[-2:] == [END_GROUP, "poweroff"]


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_a_group_that_cannot_be_ended_does_not_keep_the_host(host: Path) -> None:
    env = {"FAKE_END_GROUP_EXIT": "1", "GO3D_CLONE_RETRY_SECONDS": "0"}
    calls, log = bootstrap(host, in_an_hour(), max_hosts=2, **env)
    assert calls.count(END_GROUP) == 3
    assert "the group go3d-training-x could not be ended" in log
    assert calls[-1] == "poweroff"


class Bucket(BaseHTTPRequestHandler):
    """S3's answer to a listing of a prefix: one object, or none for a prefix that has `none`."""

    def do_GET(self) -> None:
        count = 0 if "none" in self.path else 1
        entry = "<Contents><Key>k</Key><Size>1</Size></Contents>" * count
        body = (
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Name>b</Name>'
            f"<KeyCount>{count}</KeyCount><MaxKeys>1000</MaxKeys><IsTruncated>false</IsTruncated>"
            f"{entry}</ListBucketResult>"
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.mark.skipif(shutil.which("aws") is None, reason="needs the real AWS CLI")
def test_the_real_cli_counts_objects_as_the_host_expects() -> None:
    script = (Path(cloud_module.__file__).parent / "cloud_bootstrap.sh").read_text()
    [function] = re.findall(r"^count_objects\(\) \{\n.*?^\}\n", script, re.M | re.S)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Bucket)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {
        **os.environ,
        "BUCKET": "b",
        "BUCKET_REGION": "eu-central-1",
        "AWS_ENDPOINT_URL": f"http://127.0.0.1:{server.server_port}",
        "AWS_ACCESS_KEY_ID": "x",
        "AWS_SECRET_ACCESS_KEY": "x",  # nosec B105: no secret, the server above takes any
    }
    env.pop("AWS_PROFILE", None)
    try:
        command = ["bash", "-c", f"{function}count_objects none; count_objects some"]
        done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)
    finally:
        server.shutdown()
        server.server_close()
    assert done.stdout.split() == ["0", "1"], done.stderr


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_logs_and_uploads_shortly_before_the_deadline(host: Path) -> None:
    calls, log = bootstrap(
        host,
        int(time.time()) + 120,
        FAKE_LOOP_SECONDS="3",
        GO3D_WATCH_SECONDS="1",
        GO3D_DEADLINE_MARGIN="600",
    )
    assert "deadline: the run is still going" in log
    assert len(uploads(calls)) >= 2


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_uploads_the_log_every_few_watches(host: Path) -> None:
    # 5 watches of 1 s are due after 5 s; the loop leaves a loaded runner three times that
    calls, log = bootstrap(
        host, in_an_hour(), FAKE_LOOP_SECONDS="15", GO3D_WATCH_SECONDS="1", GO3D_UPLOAD_TICKS="5"
    )
    assert len(uploads(calls)) >= 2
    # the state goes up with the log, and at the end
    assert len(pushes(calls)) >= 4
    assert "deadline:" not in log
    assert log.rstrip().endswith("done: promotion-loop finished")


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_powers_off_when_the_deadline_cannot_be_armed(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_SHUTDOWN_EXIT="1")
    assert len(calls) == 2
    assert calls[0].startswith("shutdown -P +")
    assert calls[1] == "poweroff"
    assert log == ""


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_logs_and_uploads_an_interruption_at_once(host: Path) -> None:
    process = start_bootstrap(host, in_an_hour(), FAKE_LOOP_SECONDS="120")
    wait_for_the_loop(host)
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=30)
    calls, text = outcome(host)
    assert text.rstrip().splitlines()[-1].split(": ", 1)[1].startswith("interrupted:")
    assert len(uploads(calls)) == 1
    assert calls[-2] == uploads(calls)[0]
    assert calls[-1] == "poweroff"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_pulls_the_state_after_the_generations_and_pushes_it_at_the_end(
    host: Path,
) -> None:
    calls, log = bootstrap(host, in_an_hour())
    work = host / "work" / "go-3"
    region = "--only-show-errors --region eu-central-1"
    pulls = [
        f"aws s3 sync {region} {STATE}/selfplay/ {work}/selfplay/5/",
        f"aws s3 sync {region} --exclude matches.jsonl {STATE}/models/ {work}/models/5/",
        f"aws s3 sync {region} --exclude * --include matches.jsonl {STATE}/models/ "
        f"{host / 'work' / 'state'}/",
    ]
    generations = next(i for i, call in enumerate(calls) if call.startswith("aws s3 cp --rec"))
    assert calls[generations + 1 : generations + 4] == pulls
    hidden = "--exclude .* --exclude */.*"
    # the small store first, the generations promoted but not published yet included
    assert pushes(calls) == [
        f"aws s3 sync --delete {region} --exclude * --include [0-9]*/* --include candidates/* "
        f"--include rejected/* --include matches.jsonl --include tests.jsonl {hidden} "
        f"{work}/models/5/ {STATE}/models/",
        f"aws s3 sync --delete {region} {hidden} {work}/selfplay/5/ {STATE}/selfplay/",
    ]
    # the state goes up before the last line of the log
    assert calls[-4:-2] == pushes(calls)
    assert "state: 0 self-play records, 0 interrupted matches" in log
    assert log.rstrip().endswith("done: promotion-loop finished")


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_does_not_push_the_published_generations(host: Path) -> None:
    calls, _ = bootstrap(host, in_an_hour(), FAKE_PUBLISHED="0 1")
    store = pushes(calls)[-2]
    # later filters win: the published generations stay out, one promoted on the host goes up
    assert "--include [0-9]*/* --include candidates/*" in store
    assert store.index("--exclude 0/* --exclude 1/*") > store.index("--include matches.jsonl")


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_ended_before_the_pull_does_not_push_the_state(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_NO_CUDNN="1", FAKE_DPKG_EXIT="1")
    assert "failed: installing cuDNN 9" in log
    assert pushes(calls) == []


@pytest.mark.parametrize(
    ("published", "state", "kept"),
    [
        ("a\n", "a\nb\n", "a\nb\n"),
        ("a\nb\n", "a\n", "a\nb\n"),
        ("", "a\n", "a\n"),
        ("a\n", "", "a\n"),
    ],
)
@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_keeps_the_longer_match_log(
    host: Path, published: str, state: str, kept: str
) -> None:
    bootstrap(host, in_an_hour(), FAKE_PUBLISHED_LOG=published, FAKE_STATE_LOG=state)
    assert (host / "work" / "go-3" / "models" / "5" / "matches.jsonl").read_text() == kept


@pytest.mark.parametrize(("published", "state"), [("a\nb\n", "a\nc\nd\n"), ("a\nb\n", "a\nc\n")])
@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_fails_on_match_logs_that_diverge(host: Path, published: str, state: str) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_PUBLISHED_LOG=published, FAKE_STATE_LOG=state)
    names = f"s3://{BUCKET}/5/matches.jsonl and {STATE}/models/matches.jsonl differ"
    assert f"the match logs {names}: neither continues the other" in log
    assert f"failed: pulling the state {STATE}/, exit code 1" in log
    assert (host / "work" / "go-3" / "models" / "5" / "matches.jsonl").read_text() == published
    assert pushes(calls) == []
    assert calls[-1] == "poweroff"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_ends_when_the_state_cannot_be_pulled(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_PULL_EXIT="1")
    assert log.rstrip().endswith(f"failed: pulling the state {STATE}/, exit code 1")
    assert not any(call.startswith("uv run") for call in calls)
    assert pushes(calls) == []
    assert calls[-1] == "poweroff"


# late: the process under the loop starts after the interruption
@pytest.mark.parametrize("late", ["", "1"])
@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_kills_a_loop_that_ignores_the_interruption(host: Path, late: str) -> None:
    process = start_bootstrap(
        host,
        in_an_hour(),
        FAKE_LOOP_SECONDS="113",
        FAKE_LOOP_DEAF="1",
        FAKE_LOOP_LATE=late,
        GO3D_STOP_SECONDS="2",
    )
    wait_for_the_loop(host)
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=30) == 1
    # the sleep under the loop's process got the KILL too
    left = subprocess.run(["pgrep", "-f", "^sleep 113$"], capture_output=True, text=True)
    assert left.stdout == ""
    calls, log = outcome(host)
    assert log.rstrip().splitlines()[-1].split(": ", 1)[1].startswith("interrupted:")
    assert calls[-4:-2] == pushes(calls)


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_pushes_the_state_shortly_before_the_deadline(host: Path) -> None:
    # the warning is due 3 s after the start, the loop ends after 8 s
    calls, log = bootstrap(
        host,
        int(time.time()) + 120,
        FAKE_LOOP_SECONDS="8",
        GO3D_WATCH_SECONDS="1",
        GO3D_DEADLINE_MARGIN="117",
    )
    assert "deadline: the run is still going" in log
    # once with the warning, once at the end
    assert len(pushes(calls)) == 4


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_goes_on_when_a_push_fails(host: Path) -> None:
    calls, log = bootstrap(
        host,
        in_an_hour(),
        FAKE_LOOP_SECONDS="6",
        FAKE_PUSH_EXIT="1",
        GO3D_WATCH_SECONDS="1",
        GO3D_UPLOAD_TICKS="2",
    )
    assert f"the push of the records to {STATE}/selfplay/ failed" in log
    assert f"the push of the store to {STATE}/models/ failed" in log
    assert len(pushes(calls)) >= 4
    assert log.rstrip().endswith("done: promotion-loop finished")


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_ends_the_run_on_a_spot_interruption_notice(host: Path) -> None:
    notice = host / "spot-notice"
    process = start_bootstrap(
        host,
        in_an_hour(),
        FAKE_LOOP_SECONDS="120",
        GO3D_WATCH_SECONDS="1",
        FAKE_SPOT_NOTICE=str(notice),
    )
    wait_for_the_loop(host)
    started = time.monotonic()
    notice.write_text('{"action": "terminate", "time": "2026-12-10T10:02:00Z"}')
    assert process.wait(timeout=30) == 1
    assert time.monotonic() - started < 30
    calls, log = outcome(host)
    lines = [line.split(": ", 1)[1] for line in log.rstrip().splitlines() if ": " in line]
    assert any(
        line.startswith("spot interruption: AWS reclaims the host at 2026-12-10T10:02:00Z")
        for line in lines
    )
    assert lines[-1].startswith("interrupted:")
    # the log with the notice goes up at once, so the reclaim shows even if the host dies before
    # the last upload; then the loop step stops, the state goes up, the log, and the power-off
    assert calls[-5] == uploads(calls)[-2]
    assert calls[-4:-2] == pushes(calls)
    assert calls[-2] == uploads(calls)[-1]
    assert calls[-1] == "poweroff"
    token = f"curl -fs --max-time 2 -X PUT -H X-aws-ec2-metadata-token-ttl-seconds: 60 {IMDS}"
    assert f"{token}/latest/api/token" in calls


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_without_a_metadata_service_sees_no_notice(host: Path) -> None:
    calls, log = bootstrap(
        host, in_an_hour(), FAKE_LOOP_SECONDS="3", GO3D_WATCH_SECONDS="1", FAKE_IMDS_DOWN="1"
    )
    assert sum(call.endswith(f"{IMDS}/latest/api/token") for call in calls) >= 2
    assert log.count(f"the instance metadata service {IMDS} does not answer") == 1
    assert "spot interruption" not in log
    assert log.rstrip().endswith("done: promotion-loop finished")


# the AWS CLI runner

AWS_STUB = """#!/bin/bash
printf '%s\\n' "$*" > "$AWS_ARGS"
case " $* " in *" cp - "*) cat > "$AWS_STDIN" ;; esac
echo out
echo "${FAKE_AWS_ERROR:-}" >&2
exit "${FAKE_AWS_EXIT:-0}"
"""


@pytest.fixture
def aws_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A stub of the AWS CLI on the PATH, which records its arguments and its input."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    stub = stubs / "aws"
    stub.write_text(AWS_STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{stubs}:/usr/bin:/bin")
    monkeypatch.setenv("AWS_ARGS", str(tmp_path / "args"))
    monkeypatch.setenv("AWS_STDIN", str(tmp_path / "stdin"))
    return tmp_path


@pytest.mark.skipif(os.name != "posix", reason="the stub is a shell script")
def test_aws_cli_passes_the_profile_and_the_input(aws_on_path: Path) -> None:
    output = aws_cli("personal")(["s3", "cp", "-", "s3://b/k", "--region", "r"], "ledger\n")
    assert output == "out\n"
    assert (aws_on_path / "args").read_text() == "--profile personal s3 cp - s3://b/k --region r\n"
    assert (aws_on_path / "stdin").read_text() == "ledger\n"


@pytest.mark.skipif(os.name != "posix", reason="the stub is a shell script")
def test_aws_cli_without_a_profile_uses_the_default_chain(aws_on_path: Path) -> None:
    aws_cli(None)(["sts", "get-caller-identity"], None)
    assert (aws_on_path / "args").read_text() == "sts get-caller-identity\n"


@pytest.mark.skipif(os.name != "posix", reason="the stub is a shell script")
def test_aws_cli_maps_a_failure_to_a_cloud_error(
    aws_on_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_AWS_EXIT", "254")
    monkeypatch.setenv("FAKE_AWS_ERROR", "AccessDenied")
    with pytest.raises(CloudError, match="aws ec2 describe-regions: AccessDenied"):
        aws_cli(None)(["ec2", "describe-regions"], None)


def test_aws_cli_that_cannot_start_is_a_cloud_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(CloudError, match="the AWS CLI could not start"):
        aws_cli(None)(["ec2", "describe-regions"], None)


def test_main_hands_the_profile_to_the_runner(aws) -> None:
    profiles: list[str | None] = []

    def factory(profile: str | None) -> FakeAws:
        profiles.append(profile)
        return aws

    main(["--profile", "personal", "--dry-run", *launch_args()], factory, lambda: NOW)
    main(["--dry-run", *launch_args()], factory, lambda: NOW)
    assert profiles == ["personal", None]


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_installs_a_missing_cudnn(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_NO_CUDNN="1")
    keyring = host / "work" / "cuda-keyring.deb"
    repository = "https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2404/x86_64"
    curl = "curl --proto =https --tlsv1.2 -fsSL"
    assert f"{curl} -o {keyring} {repository}/cuda-keyring_1.1-1_all.deb" in calls
    assert f"dpkg -i {keyring}" in calls
    assert "apt-get -q -y -o DPkg::Lock::Timeout=600 install libcudnn9-cuda-13" in calls
    assert log.rstrip().endswith("done: promotion-loop finished")


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_ends_when_cudnn_cannot_be_installed(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_NO_CUDNN="1", FAKE_DPKG_EXIT="1")
    assert log.rstrip().endswith("failed: installing cuDNN 9, exit code 1")
    assert not any("libcudnn9-cuda-13" in call for call in calls)
    assert calls[-1] == "poweroff"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_clones_again_after_a_failed_clone(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_CLONE_FAILS="2", GO3D_CLONE_RETRY_SECONDS="0")
    assert sum(call.startswith("git clone") for call in calls) == 3
    assert log.count("the clone failed (exit code 128), cloning again in 0 s") == 2
    assert not (host / "work" / "go-3" / "partial").exists()
    assert log.rstrip().endswith("done: promotion-loop finished")


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_ends_when_every_clone_fails(host: Path) -> None:
    calls, log = bootstrap(host, in_an_hour(), FAKE_CLONE_FAILS="9", GO3D_CLONE_RETRY_SECONDS="0")
    assert sum(call.startswith("git clone") for call in calls) == 3
    assert "failed: cloning https://github.com/lene/go-3.git at" in log
    assert not any(call.startswith("uv run") for call in calls)
    assert calls[-1] == "poweroff"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_stops_the_run_when_the_stop_marker_is_set(host: Path) -> None:
    marker = host / "stop-marker"
    process = start_bootstrap(
        host,
        in_an_hour(),
        FAKE_LOOP_SECONDS="120",
        GO3D_WATCH_SECONDS="1",
        GO3D_STOP_TICKS="2",
        FAKE_STOP_MARKER=str(marker),
    )
    wait_for_the_loop(host)
    started = time.monotonic()
    marker.write_text("stop")
    assert process.wait(timeout=30) == 0
    assert time.monotonic() - started < 30
    calls, log = outcome(host)
    lines = [line.split(": ", 1)[1] for line in log.rstrip().splitlines() if ": " in line]
    key = "training/control/20261209T120000Z-5-be4b25e/stop"
    assert f"stop requested: 2026-12-14T10:00:00+00:00 (s3://{BUCKET}/{key})" in lines
    assert lines[-1].startswith(f"stopped: the stop marker s3://{BUCKET}/{key} is set")
    head = f"aws s3api head-object --bucket {BUCKET} --key {key} --region eu-central-1"
    timeouts = "--cli-connect-timeout 5 --cli-read-timeout 5"
    assert f"{head} {timeouts} --query LastModified --output text" in calls
    # the log goes up at once, then the loop stops, the state goes up, the log and the power-off
    assert len(uploads(calls)) == 2
    assert calls[-4:-2] == pushes(calls)
    assert calls[-2] == uploads(calls)[-1]
    assert calls[-1] == "poweroff"


@pytest.mark.skipif(os.name != "posix", reason="the host runs bash")
def test_bootstrap_looks_for_the_stop_marker_every_few_watches(host: Path) -> None:
    calls, log = bootstrap(
        host, in_an_hour(), FAKE_LOOP_SECONDS="6", GO3D_WATCH_SECONDS="1", GO3D_STOP_TICKS="2"
    )
    # a slow runner watches longer, so only the repetition is certain
    assert sum(call.startswith("aws s3api head-object") for call in calls) >= 2
    assert "stop requested" not in log
    assert log.rstrip().endswith("done: promotion-loop finished")


def test_the_stop_marker_is_written_to_the_control_prefix(aws) -> None:
    request_stop(aws, BUCKET, "eu-central-1", RUN_ID, NOW)
    marker = f"s3://{BUCKET}/training/control/{RUN_ID}/stop"
    assert aws.objects[marker] == "stop requested at 2026-12-09T12:00:00Z\n"
    assert stop_marker_key(RUN_ID) == f"training/control/{RUN_ID}/stop"


def test_a_writer_gets_the_lines_that_cloud_run_prints(aws, capsys) -> None:
    run(aws, *launch_args())
    printed = capsys.readouterr().out.splitlines()
    written: list[str] = []
    launch(parse_options(launch_args()), FakeAws(), lambda: NOW, written.append)
    assert written == printed
    assert capsys.readouterr().out == ""


def test_host_loop_options_name_what_the_host_refuses() -> None:
    assert host_loop_options(["--size", "5", "--promotions", "1"]).size == 5
    for args, problem in [
        (["--size", "5"], "required: --promotions"),
        (["--size", "6", "--promotions", "1"], "invalid choice"),
        (["--size", "5", "--promotions", "1", "--bucket", "go3d-x"], "adds --bucket"),
        (["--size", "5", "--promotions", "1", "--log", "x.log"], "adds --log"),
        (["--size", "5", "--promotions", "1", "--match-games", "3"], "must be even"),
        (["--size", "5", "--promotions", "1", "--help"], "exited"),
    ]:
        with pytest.raises(CloudError, match=problem):
            host_loop_options(args)
