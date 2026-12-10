"""Run one-off ECS release tasks and verify the Celery rollout."""

import os
import shlex
import subprocess
import time


def assert_release_branch(branch):
    ref = f"refs/heads/{branch}"
    head = subprocess.check_output(
        ["git", "ls-remote", "--exit-code", "origin", ref], text=True
    ).split()[0]
    if os.environ["GITHUB_REF"] != ref or head != os.environ["GITHUB_SHA"]:
        raise RuntimeError(f"A newer {branch} commit has superseded this deployment")


def task_container(ecs, task_definition, name):
    task = ecs.describe_task_definition(taskDefinition=task_definition)[
        "taskDefinition"
    ]
    (container,) = (
        item for item in task["containerDefinitions"] if item["name"] == name
    )
    return task["taskDefinitionArn"], container


def service_tasks(ecs, cluster, **filters):
    pages = ecs.get_paginator("list_tasks").paginate(cluster=cluster, **filters)
    return [arn for page in pages for arn in page["taskArns"]]


def wait_for_tasks(ecs, cluster, tasks, attempts):
    for start in range(0, len(tasks), 100):
        ecs.get_waiter("tasks_stopped").wait(
            cluster=cluster,
            tasks=tasks[start : start + 100],
            WaiterConfig={"Delay": 15, "MaxAttempts": attempts},
        )


def describe_tasks(ecs, cluster, tasks):
    for start in range(0, len(tasks), 100):
        response = ecs.describe_tasks(cluster=cluster, tasks=tasks[start : start + 100])
        if any(failure["reason"] != "MISSING" for failure in response["failures"]):
            raise RuntimeError(f"Could not inspect ECS tasks: {response['failures']}")
        yield from response["tasks"]


def stopping_service_tasks(ecs, service):
    tasks = service_tasks(ecs, service, serviceName=service, desiredStatus="STOPPED")
    return [
        task["taskArn"]
        for task in describe_tasks(ecs, service, tasks)
        if task["lastStatus"] != "STOPPED"
    ]


def wait_for_worker(ecs, service, digest):
    ecs.get_waiter("services_stable").wait(cluster=service, services=[service])
    (deployed,) = ecs.describe_services(cluster=service, services=[service])["services"]
    revision, worker = task_container(ecs, deployed["taskDefinition"], "worker")
    if not deployed["runningCount"] or not worker["image"].endswith(f"@{digest}"):
        raise RuntimeError(f"{service} did not stabilize on the release image")
    # ECS may report stability while tasks marked for shutdown are still exiting.
    wait_for_tasks(ecs, service, stopping_service_tasks(ecs, service), 24)

    # Allow time for tasks started by autoscaling to pass their Celery health checks.
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        (deployed,) = ecs.describe_services(cluster=service, services=[service])[
            "services"
        ]
        if deployed["taskDefinition"] != revision:
            break
        tasks = service_tasks(ecs, service, serviceName=service)
        running = list(describe_tasks(ecs, service, tasks))
        if len(running) >= max(1, deployed["desiredCount"]) and all(
            task["taskDefinitionArn"] == revision
            and task["lastStatus"] == "RUNNING"
            and task.get("healthStatus") == "HEALTHY"
            for task in running
        ):
            return
        time.sleep(5)
    raise RuntimeError(f"{service} has no healthy deployment on the release image")


def check_task(
    ecs,
    logs,
    cluster,
    network,
    task_definition,
    container,
    command,
    *,
    started_by,
    log_group,
    log_prefix,
    before_start=None,
    show_logs=False,
    stop_on_timeout=False,
):
    from botocore.exceptions import ClientError, WaiterError

    # Cancelled workflows can leave a task running. Let it finish before retrying.
    wait_for_tasks(ecs, cluster, service_tasks(ecs, cluster, startedBy=started_by), 180)
    if before_start is not None:
        before_start()
    result = ecs.run_task(
        cluster=cluster,
        taskDefinition=task_definition,
        launchType="FARGATE",
        networkConfiguration=network,
        startedBy=started_by,
        overrides={"containerOverrides": [{"name": container, "command": command}]},
    )
    if result["failures"]:
        raise RuntimeError(f"Could not start {started_by}: {result['failures']}")
    (task,) = result["tasks"]
    arn = task["taskArn"]
    print(f"Waiting for {started_by} task {arn}", flush=True)
    try:
        wait_for_tasks(ecs, cluster, [arn], 40 if stop_on_timeout else 180)
    except WaiterError:
        if stop_on_timeout:
            ecs.stop_task(cluster=cluster, task=arn, reason=f"{started_by} timed out")
        raise
    (task,) = ecs.describe_tasks(cluster=cluster, tasks=[arn])["tasks"]
    (result,) = (item for item in task["containers"] if item["name"] == container)
    passed = result.get("exitCode") == 0
    if passed and not show_logs:
        return

    try:
        events = logs.get_log_events(
            logGroupName=log_group,
            logStreamName=f"{log_prefix}/{container}/{arn.rsplit('/', 1)[-1]}",
            limit=30,
        )["events"]
        for event in events:
            print(event["message"], flush=True)
    except ClientError as exc:
        print(f"Could not read the {started_by} task log: {exc}", flush=True)
    if passed:
        return
    raise RuntimeError(
        f"{started_by} failed: {task.get('stoppedReason')} {result.get('reason', '')}"
    )


def migration_command(lock_dir):
    # Serialize retries on EFS even if ECS has not listed the earlier task yet.
    # Check the ledger before Schematic can initialize a database.
    return shlex.join(
        [
            "flock",
            "--timeout",
            "600",
            f"{lock_dir}/.schema-migrations.lock",
            "bash",
            "-ec",
            "./schematic --version src/olympia/migrations && "
            "exec ./schematic src/olympia/migrations",
        ]
    )
