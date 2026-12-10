"""Apply the parallel production stack from a protected GitHub Actions job."""

import json
from http.client import HTTPException
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import urlopen

import yaml

from infra.scripts.ecs_release import (
    assert_release_branch,
    run_migrations,
    wait_for_worker,
)

PARAMETER = "/atn/prod/released-image-digest"
SECRET_PREFIX = "atn/prod/fargate"
REGISTRY = "768512802988.dkr.ecr.us-west-2.amazonaws.com"
PROD_REPO = "atn-prod-addons-server"
PREFIX = "thunderbird-addons-prod-"
URN = "urn:pulumi:prod::thunderbird-addons::"
TASK_DEFINITION = "aws:ecs/taskDefinition:TaskDefinition"
SCHEDULE_TARGET = f"{URN}**aws:scheduler/schedule:Schedule::{PREFIX}*"
SERVICE_TARGET = f"{URN}**aws:ecs/service:Service::{PREFIX}*"
WORKER = f"{PREFIX}worker"
WORKER_TARGET = f"{URN}**aws:ecs/service:Service::{WORKER}"
ALLOWED_OPERATIONS = {"same", "read", "refresh", "create", "update"}
TASK_REPLACEMENTS = {"replace", "create-replacement", "delete-replaced"}
AUTOSCALING_DELETES = {
    "aws:appautoscaling/target:Target",
    "aws:appautoscaling/policy:Policy",
    "tb:autoscale:EcsServiceAutoscaler",
}
SERVICES = {
    "web": "web",
    "search": "web",
    "worker": "worker",
    "versioncheck": "versioncheck",
}

# The standalone cron task mounts EFS with the same access point and identity as
# the services. This check exercises NFS access without running Django or cron.
STORAGE_CHECK = """
import os
from pathlib import Path

root = Path("/var/addons")
writable = os.environ["READ_ONLY"] == "false"
assert (os.geteuid(), os.getegid()) == (9500, 9500), "Unexpected task identity"
assert bool(os.statvfs(root).f_flag & os.ST_RDONLY) != writable, "Unexpected EFS mount mode"

for directory in ("files", "guarded-addons", "shared_storage/uploads", "shared_storage/tmp"):
    path = root / directory
    with os.scandir(path) as children:
        next(children, None)
    if writable:
        assert os.access(path, os.W_OK | os.X_OK), f"EFS write permission denied: {directory}"
    info = path.stat()
    print(f"EFS directory accessible: {directory} ({info.st_uid}:{info.st_gid}, {info.st_mode & 0o777:o})")

def check_package(files):
    # Stream the EFS directory so sampling doesn't enumerate every add-on.
    scanned = 0
    with os.scandir(files) as folders:
        for folder in folders:
            if not folder.name.isdecimal() or not folder.is_dir():
                continue
            package = next(Path(folder.path).glob("*.xpi"), None)
            if package is not None:
                with package.open("rb") as archive:
                    assert archive.read(2) == b"PK", "EFS sample isn't an XPI archive"
                print("Existing EFS package is readable")
                return
            scanned += 1
            if scanned == 128:
                break
    raise RuntimeError(f"No XPI found in {scanned} sampled add-on directories")

check_package(root / "files")
"""


def run(*command, capture=False, **options):
    return subprocess.run(
        command, check=True, text=True, capture_output=capture, **options
    ).stdout


def aws(*args):
    return json.loads(run("aws", *args, "--output", "json", capture=True))


def pulumi(*args, capture=False):
    return run(
        "pulumi",
        *args,
        "--stack",
        os.environ["PULUMI_STACK"],
        "--non-interactive",
        capture=capture,
    )


def assert_current_branch():
    assert_release_branch("production")


def read_released_image():
    try:
        return aws("ssm", "get-parameter", "--name", PARAMETER)["Parameter"]["Value"]
    except subprocess.CalledProcessError as error:
        if "(ParameterNotFound)" not in error.stderr:
            raise
        return ""


def check_app_secrets(deployment):
    # Pulumi rejects write, worker and schedule flags when services are paused.
    if not deployment["servicesEnabled"]:
        return
    required = ["mysql_ro", "api_key_secret"]
    if deployment["writable"]:
        required.append("mysql")
    for name in required:
        path = f"{SECRET_PREFIX}/{name}"
        try:
            secret = aws("secretsmanager", "describe-secret", "--secret-id", path)
        except subprocess.CalledProcessError as error:
            if "(ResourceNotFoundException)" not in error.stderr:
                raise
            raise RuntimeError(
                f"Required Secrets Manager secret {path} is missing"
            ) from None
        versions = secret.get("VersionIdsToStages", {})
        if secret.get("DeletedDate") or not any(
            "AWSCURRENT" in stages for stages in versions.values()
        ):
            raise RuntimeError(
                f"Required Secrets Manager secret {path} has no usable current version"
            )


def check_digest(digest):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("A full SHA-256 image digest is required")


def check_image(digest):
    check_digest(digest)
    aws(
        "ecr",
        "describe-images",
        "--repository-name",
        PROD_REPO,
        "--image-ids",
        f"imageDigest={digest}",
    )


def apply_plan(label, *targets, apply=True):
    print(f"::group::{label}", flush=True)
    try:
        with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as temporary:
            plan_path = str(Path(temporary) / "update.plan")
            preview = json.loads(
                pulumi(
                    "preview",
                    *targets,
                    "--refresh",
                    "--json",
                    "--save-plan",
                    plan_path,
                    capture=True,
                )
            )
            for step in preview["steps"]:
                kind, name = step["urn"].split("::")[-2:]
                kind = kind.split("$")[-1]
                operation = step["op"]
                if operation not in {"same", "refresh"}:
                    print(f"{operation}\t{step['urn']}", flush=True)
                allowed = (
                    operation in ALLOWED_OPERATIONS
                    or (
                        operation == "import"
                        and kind == "aws:secretsmanager/secret:Secret"
                        and name == f"{PREFIX}celery_broker"
                    )
                    or (
                        operation in TASK_REPLACEMENTS
                        and kind == TASK_DEFINITION
                        and name.startswith(PREFIX)
                    )
                    or (
                        operation == "delete"
                        and kind in AUTOSCALING_DELETES
                        and name.startswith(PREFIX)
                    )
                    or (
                        operation in TASK_REPLACEMENTS | {"delete"}
                        and kind == "aws:ec2/securityGroupRule:SecurityGroupRule"
                        and name.startswith(f"{PREFIX}sg-lb-")
                    )
                )
                if not allowed:
                    raise RuntimeError(
                        f"Unexpected plan operation: {operation} on {step['urn']}"
                    )
            if apply:
                assert_current_branch()
                pulumi(
                    "up",
                    *targets,
                    "--refresh",
                    "--plan",
                    plan_path,
                    "--skip-preview",
                    "--yes",
                )
    except subprocess.CalledProcessError as error:
        # Pulumi sends provider diagnostics in the preview JSON on stdout.
        try:
            diagnostics = json.loads(error.stdout or "{}").get("diagnostics") or []
        except json.JSONDecodeError:
            diagnostics = []
        for diagnostic in diagnostics:
            if diagnostic.get("severity") == "error":
                print(diagnostic["message"], flush=True)
        raise
    finally:
        print("::endgroup::", flush=True)


def verify_task_definition(task_definition, digest, *, writable=None):
    response = aws(
        "ecs", "describe-task-definition", "--task-definition", task_definition
    )
    expected = f"{REGISTRY}/{PROD_REPO}@{digest}"
    containers = response["taskDefinition"]["containerDefinitions"]
    if not containers or any(
        container["image"] != expected for container in containers
    ):
        raise RuntimeError(f"Unexpected image in {task_definition}")
    if writable is not None:
        web = next(
            (container for container in containers if container["name"] == "web"), {}
        )
        variables = {item["name"]: item["value"] for item in web.get("environment", [])}
        read_only = "false" if writable else "true"
        if variables.get("READ_ONLY") != read_only:
            raise RuntimeError(f"Unexpected write mode in {task_definition}")


def services_below_minimum(minimums):
    below_minimum = []
    for service, minimum in minimums.items():
        if not minimum:
            continue
        response = aws(
            "ecs",
            "describe-services",
            "--cluster",
            PREFIX + SERVICES[service],
            "--services",
            PREFIX + service,
        )
        (deployed,) = response["services"]
        if deployed["desiredCount"] < minimum:
            below_minimum.append(service)
    return below_minimum


def verify_services(digest, minimums, writable):
    for service, cluster in SERVICES.items():
        cluster_name = PREFIX + cluster
        name = PREFIX + service
        minimum = minimums[service]
        describe = (
            "ecs",
            "describe-services",
            "--cluster",
            cluster_name,
            "--services",
            name,
        )
        if minimum:
            # The ECS waiter also considers a service stable at zero tasks.
            deadline = time.monotonic() + 300
            while aws(*describe)["services"][0]["desiredCount"] < minimum:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"Service {name} did not reach its minimum {minimum}"
                    )
                time.sleep(5)
        run(
            "aws",
            "ecs",
            "wait",
            "services-stable",
            "--cluster",
            cluster_name,
            "--services",
            name,
        )
        (deployed,) = aws(*describe)["services"]
        desired, running = deployed["desiredCount"], deployed["runningCount"]
        if min(desired, running) < minimum or (minimum == 0 and (desired or running)):
            raise RuntimeError(
                f"Unexpected capacity for {name}: {desired} desired, {running} running"
            )
        verify_task_definition(
            deployed["taskDefinition"],
            digest,
            writable=writable if service == "search" else None,
        )


def verify_public_search():
    url = (
        "https://services.addons.thunderbird.net/api/v4/addons/search/"
        f"?app=thunderbird&page_size=10&release_check={time.time_ns()}"
    )
    try:
        with urlopen(url, timeout=15) as response:
            payload = json.load(response)
    except HTTPError as error:
        if error.code in {429, 502, 503, 504}:
            return f"Production search probe received HTTP {error.code}"
        raise RuntimeError(f"Production search returned HTTP {error.code}") from error
    except (OSError, HTTPException) as error:
        return f"Production search probe could not reach the API: {error}"
    except ValueError as error:
        raise RuntimeError("Production search returned an invalid response") from error
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or not results:
        raise RuntimeError("Production search returned no Thunderbird add-ons")
    return None


def cron_task_configuration():
    outputs = json.loads(pulumi("stack", "output", "--json", capture=True))
    network = {
        "awsvpcConfiguration": {
            "subnets": outputs["private_subnet_ids"],
            "securityGroups": [outputs["production_worker_security_group_id"]],
            "assignPublicIp": "DISABLED",
        }
    }
    return outputs["cron_task_definition_arn"], network


def check_storage():
    cluster = WORKER
    task_definition, network = cron_task_configuration()
    definition = aws(
        "ecs", "describe-task-definition", "--task-definition", task_definition
    )
    if (
        not definition["taskDefinition"]["volumes"][0]["efsVolumeConfiguration"][
            "authorizationConfig"
        ]["iam"]
        == "ENABLED"
    ):
        raise RuntimeError(
            "The storage check requires the production EFS access point and IAM"
        )
    overrides = {
        "containerOverrides": [
            {"name": "cron", "command": ["python3", "-c", STORAGE_CHECK]}
        ]
    }
    result = aws(
        "ecs",
        "run-task",
        "--cluster",
        cluster,
        "--launch-type",
        "FARGATE",
        "--task-definition",
        task_definition,
        "--overrides",
        json.dumps(overrides),
        "--network-configuration",
        json.dumps(network),
    )
    if result["failures"]:
        raise RuntimeError(f"EFS check task failed to start: {result['failures']}")
    (task,) = result["tasks"]
    arn = task["taskArn"]
    try:
        run("aws", "ecs", "wait", "tasks-stopped", "--cluster", cluster, "--tasks", arn)
    except subprocess.CalledProcessError:
        aws(
            "ecs",
            "stop-task",
            "--cluster",
            cluster,
            "--task",
            arn,
            "--reason",
            "EFS check timed out",
        )
        raise
    result = aws("ecs", "describe-tasks", "--cluster", cluster, "--tasks", arn)
    (task,) = result["tasks"]
    container = next(
        (item for item in task["containers"] if item["name"] == "cron"), {}
    )
    if container.get("exitCode") is not None:
        task_id = arn.rsplit("/", 1)[-1]
        events = aws(
            "logs",
            "get-log-events",
            "--log-group-name",
            f"/ecs/{PREFIX}cron",
            "--log-stream-name",
            f"cron/cron/{task_id}",
        )["events"]
        for event in events:
            print(event["message"], flush=True)
    if container.get("exitCode") != 0:
        raise RuntimeError(
            f"EFS check failed: {task.get('stoppedReason')} {container.get('reason', '')}"
        )


def get_schedule(name):
    return aws(
        "scheduler",
        "get-schedule",
        "--group-name",
        f"{PREFIX}cron",
        "--name",
        PREFIX + name,
    )


def any_schedule_enabled(names):
    for name in names:
        try:
            if get_schedule(name)["State"] == "ENABLED":
                return True
        except subprocess.CalledProcessError as error:
            if "(ResourceNotFoundException)" not in (error.stderr or ""):
                raise
    return False


def verify_schedules(resources, digest, enabled):
    outputs = json.loads(pulumi("stack", "output", "--json", capture=True))
    task_definition = outputs["cron_task_definition_arn"]
    verify_task_definition(task_definition, digest)
    for name in resources["aws:scheduler:ScheduledTasks"]:
        schedule = get_schedule(name)
        if schedule["Target"]["EcsParameters"]["TaskDefinitionArn"] != task_definition:
            raise RuntimeError(f"Unexpected cron revision in {name}")
        if schedule["State"] != ("ENABLED" if enabled else "DISABLED"):
            raise RuntimeError(f"Unexpected state in schedule {name}")


def migrate_database(digest):
    import boto3

    task_definition, network = cron_task_configuration()
    run_migrations(
        boto3.client("ecs"),
        boto3.client("logs"),
        "prod",
        network,
        task_definition,
        digest,
    )


def verify_worker(digest):
    import boto3

    wait_for_worker(boto3.client("ecs"), WORKER, digest)


def main():
    config = yaml.safe_load(Path("config.prod.yaml").read_text())
    deployment, resources = config["deployment"], config["resources"]
    check_app_secrets(deployment)
    apply = os.environ["APPLY"] == "true"
    released = read_released_image()
    candidate = os.environ.get("RELEASE_IMAGE_DIGEST")
    if apply and not candidate:
        raise RuntimeError("A production apply requires an image built by this run")
    digest = released or candidate or ""
    check_image(candidate if apply else digest)
    if not released:
        os.environ["ATN_PROD_BOOTSTRAP"] = "true"

    os.environ["ATN_PROD_IMAGE_DIGEST"] = digest
    try:
        pulumi("config", "refresh", "--force", capture=True)
    except subprocess.CalledProcessError as error:
        if released or "no previous deployment" not in error.stderr:
            raise

    minimums = {service: 0 for service in SERVICES}
    autoscaling = resources["tb:autoscale:EcsServiceAutoscaler"]
    if deployment["servicesEnabled"]:
        minimums.update(
            (service, config["min_capacity"])
            for service, config in autoscaling.items()
            if service != "worker" or deployment["workersEnabled"]
        )
        minimums["search"] = resources["aws:ecs:Service"]["search"]["desired_count"]
    # Keep this snapshot through the saved-plan apply. Enabled services below
    # their floor get an explicit ECS desired count in the Pulumi plan.
    os.environ["ATN_PROD_SERVICES_BELOW_MINIMUM"] = ",".join(
        services_below_minimum(minimums)
    )
    if not apply:
        apply_plan("Production infrastructure preview", apply=False)
        return

    if (
        released
        and not deployment["workersEnabled"]
        and any_schedule_enabled(resources["aws:scheduler:ScheduledTasks"])
    ):
        apply_plan("Pause production schedules", "--target", SCHEDULE_TARGET)
        verify_schedules(resources, digest, enabled=False)

    os.environ["ATN_PROD_IMAGE_DIGEST"] = candidate
    if deployment["writable"]:
        # Prepare infrastructure and register the new revisions before running
        # migrations. Services and their autoscalers can depend on one another.
        apply_plan(
            "Prepare production release",
            "--exclude",
            SERVICE_TARGET,
            "--exclude",
            f"{URN}**aws:appautoscaling/target:Target::{PREFIX}*",
            "--exclude",
            f"{URN}**aws:appautoscaling/policy:Policy::{PREFIX}*",
            "--exclude",
            SCHEDULE_TARGET,
        )
        migrate_database(candidate)

    if deployment["workersEnabled"]:
        apply_plan("Production Celery workers", "--target", WORKER_TARGET)
        verify_worker(candidate)

    apply_plan(
        "Production application and infrastructure", "--exclude", SCHEDULE_TARGET
    )
    verify_services(candidate, minimums, deployment["writable"])
    os.environ.pop("ATN_PROD_SERVICES_BELOW_MINIMUM")
    check_storage()
    search_error = verify_public_search() if deployment["servicesEnabled"] else None
    apply_plan("Production schedules", "--target", SCHEDULE_TARGET)
    verify_schedules(resources, candidate, deployment["schedulesEnabled"])

    if candidate != released:
        aws(
            "ssm",
            "put-parameter",
            "--name",
            PARAMETER,
            "--type",
            "String",
            "--value",
            candidate,
            "--overwrite",
        )

    if search_error:
        # Missing a response cannot establish an application regression.
        raise RuntimeError(search_error)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        if error.stderr:
            print(error.stderr, flush=True)
        raise SystemExit(error.returncode)
