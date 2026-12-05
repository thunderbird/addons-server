"""Initialize the stage search index from a task inside the stage VPC."""

import os

import boto3
from botocore.exceptions import ClientError


WORKER = "thunderbird-addons-stage-worker"
TASK_FAMILY = "thunderbird-addons-stage-search-bootstrap"
CONTAINER = "search-bootstrap"
STARTED_BY = "atn-stage-search-bootstrap"
LOG_GROUP = "/ecs/thunderbird-addons-stage-cron"


def start_task(ecs):
    service, = ecs.describe_services(cluster=WORKER, services=[WORKER])["services"]
    task_definition = ecs.describe_task_definition(taskDefinition=TASK_FAMILY)["taskDefinition"]
    container, = task_definition["containerDefinitions"]
    digest = os.environ["ATN_STAGE_IMAGE_DIGEST"]
    if not container["image"].endswith("@" + digest):
        raise SystemExit("Stage search task does not use the release image.")

    result = ecs.run_task(
        cluster=WORKER,
        taskDefinition=task_definition["taskDefinitionArn"],
        launchType="FARGATE",
        networkConfiguration=service["networkConfiguration"],
        startedBy=STARTED_BY,
    )
    if result["failures"]:
        raise SystemExit(f"Could not start the stage search task: {result['failures']}")
    task, = result["tasks"]
    return task["taskArn"]


def main():
    ecs = boto3.client("ecs")
    # A cancelled release can leave its task running. Wait for it on retry.
    tasks = ecs.list_tasks(cluster=WORKER, startedBy=STARTED_BY)["taskArns"]
    if tasks:
        task_arn, = tasks
    else:
        task_arn = start_task(ecs)
    print(f"Waiting for stage search task {task_arn}", flush=True)
    ecs.get_waiter("tasks_stopped").wait(
        cluster=WORKER, tasks=[task_arn], WaiterConfig={"Delay": 15, "MaxAttempts": 140}
    )
    task, = ecs.describe_tasks(cluster=WORKER, tasks=[task_arn])["tasks"]
    container = next((item for item in task["containers"] if item["name"] == CONTAINER), {})
    if container.get("exitCode") == 0:
        print("The stage search catalog is ready.")
        return

    task_id = task_arn.rsplit("/", 1)[-1]
    try:
        logs = boto3.client("logs").get_log_events(
            logGroupName=LOG_GROUP, logStreamName=f"{CONTAINER}/{CONTAINER}/{task_id}", limit=30
        )
        for event in logs["events"]:
            print(event["message"])
    except ClientError as exc:
        print(f"Could not read the stage search task log: {exc}")
    raise SystemExit(f"Stage search initialization failed: {task.get('stoppedReason')}")


if __name__ == "__main__":
    main()
