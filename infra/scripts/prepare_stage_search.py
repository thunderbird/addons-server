"""Migrate stage, initialize its private search, and release Celery first."""

import os
from pathlib import Path
import subprocess
import sys

import boto3
import yaml

from infra.scripts.ecs_release import (
    assert_release_branch,
    check_task,
    migration_command,
    service_tasks,
    stopping_service_tasks,
    task_container,
    wait_for_tasks,
    wait_for_worker,
)

WORKER = "thunderbird-addons-stage-worker"
TASK_FAMILY = "thunderbird-addons-stage-search-bootstrap"
CONTAINER = "search-bootstrap"
STARTED_BY = "atn-stage-search-bootstrap"
LOG_GROUP = "/ecs/thunderbird-addons-stage-cron"
WORKER_SCALING = {
    "ServiceNamespace": "ecs",
    "ScalableDimension": "ecs:service:DesiredCount",
    "ResourceId": f"service/{WORKER}/{WORKER}",
}
SCALING_PAUSED = dict.fromkeys(
    (
        "DynamicScalingInSuspended",
        "DynamicScalingOutSuspended",
        "ScheduledScalingSuspended",
    ),
    True,
)


def worker_service(ecs):
    (service,) = ecs.describe_services(cluster=WORKER, services=[WORKER])["services"]
    return service


def search_endpoint(container):
    return next(
        (
            item["value"]
            for item in container["environment"]
            if item["name"] == "STAGE_SEARCH_URL"
        ),
        None,
    )


def stop_worker(ecs, scaling):
    print("Pausing the stage worker while the private catalog builds.", flush=True)
    scaling.register_scalable_target(
        **WORKER_SCALING, MinCapacity=0, SuspendedState=SCALING_PAUSED
    )
    tasks = service_tasks(ecs, WORKER, serviceName=WORKER)
    ecs.update_service(cluster=WORKER, service=WORKER, desiredCount=0)
    ecs.get_waiter("services_stable").wait(cluster=WORKER, services=[WORKER])
    tasks.extend(stopping_service_tasks(ecs, WORKER))
    wait_for_tasks(ecs, WORKER, list(dict.fromkeys(tasks)), 24)
    service = worker_service(ecs)
    if service["desiredCount"] or service["runningCount"] or service["pendingCount"]:
        raise SystemExit("The old stage worker did not stop.")


def restore_worker(ecs, scaling, desired_count):
    config = yaml.safe_load(
        Path(__file__)
        .resolve()
        .parents[1]
        .joinpath("pulumi/config.stage.yaml")
        .read_text()
    )
    worker = config["resources"]["tb:autoscale:EcsServiceAutoscaler"]["worker"]
    suspend = worker.get("suspend", False)
    minimum = worker["min_capacity"]
    maximum = worker["max_capacity"]
    ecs.update_service(
        cluster=WORKER,
        service=WORKER,
        desiredCount=max(minimum, min(maximum, desired_count)),
    )
    scaling.register_scalable_target(
        **WORKER_SCALING,
        MinCapacity=minimum,
        MaxCapacity=maximum,
        SuspendedState={
            "DynamicScalingInSuspended": suspend
            or worker.get("disable_scale_in", False),
            "DynamicScalingOutSuspended": suspend,
            "ScheduledScalingSuspended": suspend,
        },
    )


def main(worker_release):
    ecs = boto3.client("ecs")
    scaling = boto3.client("application-autoscaling")
    logs = boto3.client("logs")
    service = worker_service(ecs)
    network = service["networkConfiguration"]
    task_definition, bootstrap = task_container(ecs, TASK_FAMILY, CONTAINER)
    _, worker = task_container(ecs, service["taskDefinition"], "worker")
    digest = os.environ["ATN_STAGE_IMAGE_DIGEST"]
    endpoint = search_endpoint(bootstrap)
    if not endpoint or not bootstrap["image"].endswith("@" + digest):
        raise SystemExit(
            "Stage search task does not use the release image and private endpoint."
        )

    (target,) = scaling.describe_scalable_targets(
        ServiceNamespace="ecs",
        ResourceIds=[WORKER_SCALING["ResourceId"]],
        ScalableDimension=WORKER_SCALING["ScalableDimension"],
    )["ScalableTargets"]
    paused = target["MinCapacity"] == 0 and target["SuspendedState"] == SCALING_PAUSED
    switch_backend = search_endpoint(worker) != endpoint
    command = bootstrap["command"] + (["--rebuild"] if switch_backend else [])
    environment = {item["name"]: item["value"] for item in bootstrap["environment"]}
    migrate = environment.get("ATN_RUN_MIGRATIONS")
    if environment.get("BOOTSTRAP_SAFE") != "true" or migrate not in ("true", "false"):
        raise RuntimeError("Unexpected write mode in the stage search task definition")
    if migrate == "true":
        # Stage owns the access-point root before the app creates shared_storage.
        # Give Schematic writer settings only for the migration command.
        command = [
            "bash",
            "-ec",
            "BOOTSTRAP_SAFE=false NETAPP_STORAGE_ROOT=/var/addons "
            f"{migration_command('/var/addons')} && "
            'exec ./docker/docker-entrypoint.sh "$@"',
            CONTAINER,
            *command,
        ]
    try:
        if switch_backend:
            stop_worker(ecs, scaling)
        check_task(
            ecs,
            logs,
            WORKER,
            network,
            task_definition,
            CONTAINER,
            command,
            started_by=STARTED_BY,
            log_group=LOG_GROUP,
            log_prefix=CONTAINER,
            before_start=lambda: assert_release_branch("master"),
        )
        subprocess.run(worker_release, check=True)
        if switch_backend:
            ecs.get_waiter("services_stable").wait(cluster=WORKER, services=[WORKER])
            updated_service = worker_service(ecs)
            _, updated_worker = task_container(
                ecs, updated_service["taskDefinition"], "worker"
            )
            if (
                any(
                    updated_service[count]
                    for count in ("desiredCount", "runningCount", "pendingCount")
                )
                or search_endpoint(updated_worker) != endpoint
            ):
                raise SystemExit(
                    "The stage worker did not switch to private search at zero capacity."
                )
    finally:
        if switch_backend or paused:
            restore_worker(ecs, scaling, service["desiredCount"])

    wait_for_worker(ecs, WORKER, digest)
    _, worker = task_container(ecs, worker_service(ecs)["taskDefinition"], "worker")
    if search_endpoint(worker) != endpoint:
        raise SystemExit("The stage worker did not switch to private search.")


if __name__ == "__main__":
    main(sys.argv[1:])
