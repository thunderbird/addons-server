"""Test the ECS migration and worker barriers without touching AWS."""

import os
from unittest import TestCase
from unittest.mock import Mock, call, patch

from infra.scripts import ecs_release, prepare_stage_search


class ReleaseTaskTests(TestCase):
    def test_failed_migration_task_blocks_the_release(self):
        ecs, logs = Mock(), Mock()
        ecs.get_paginator.return_value.paginate.return_value = [{"taskArns": ["old"]}]
        ecs.run_task.return_value = {"tasks": [{"taskArn": "new"}], "failures": []}
        ecs.describe_tasks.return_value = {
            "tasks": [{"containers": [{"name": "cron", "exitCode": 1}]}],
        }
        logs.get_log_events.return_value = {"events": []}

        with self.assertRaisesRegex(RuntimeError, "database-migrations failed"):
            ecs_release.check_task(
                ecs,
                logs,
                "worker",
                {},
                "cron:2",
                "cron",
                ["schematic"],
                started_by="database-migrations",
                log_group="logs",
                log_prefix="cron",
            )

        waiter = ecs.get_waiter.return_value.wait
        options = {"Delay": 15, "MaxAttempts": 180}
        self.assertEqual(
            waiter.call_args_list,
            [
                call(cluster="worker", tasks=["old"], WaiterConfig=options),
                call(cluster="worker", tasks=["new"], WaiterConfig=options),
            ],
        )

    def test_read_only_stage_skips_migrations(self):
        cron = {
            "image": "repo@sha",
            "environment": [{"name": "BOOTSTRAP_SAFE", "value": "true"}],
        }
        with (
            patch.object(ecs_release, "task_container", return_value=("cron:2", cron)),
            patch.object(ecs_release, "check_task") as run_task,
        ):
            ecs_release.run_migrations(Mock(), Mock(), "stage", {}, "cron", "sha")

        run_task.assert_not_called()

    def test_missing_write_flag_blocks_migrations(self):
        cron = {"image": "repo@sha", "environment": []}
        with (
            patch.object(ecs_release, "task_container", return_value=("cron:2", cron)),
            patch.object(ecs_release, "check_task") as run_task,
            self.assertRaisesRegex(RuntimeError, "require a writable task definition"),
        ):
            ecs_release.run_migrations(Mock(), Mock(), "prod", {}, "cron", "sha")

        run_task.assert_not_called()


class WorkerBarrierTests(TestCase):
    def test_waits_for_old_workers_still_exiting_after_ecs_is_stable(self):
        ecs = Mock()
        ecs.describe_services.return_value = {
            "services": [
                {"desiredCount": 1, "runningCount": 1, "taskDefinition": "worker:2"}
            ],
        }
        ecs.get_paginator.return_value.paginate.side_effect = [
            [{"taskArns": ["stopped", "stopping"]}],
            [{"taskArns": ["ready"]}],
            [{"taskArns": ["ready"]}],
        ]
        task = {
            "taskArn": "ready",
            "taskDefinitionArn": "worker:2",
            "lastStatus": "RUNNING",
        }
        ecs.describe_tasks.side_effect = [
            {
                "failures": [],
                "tasks": [
                    {"taskArn": "stopped", "lastStatus": "STOPPED"},
                    {"taskArn": "stopping", "lastStatus": "STOPPING"},
                ],
            },
            {"failures": [], "tasks": [dict(task, healthStatus="UNKNOWN")]},
            {"failures": [], "tasks": [dict(task, healthStatus="HEALTHY")]},
        ]
        with (
            patch.object(
                ecs_release,
                "task_container",
                return_value=("worker:2", {"image": "repo@new"}),
            ),
            patch.object(ecs_release.time, "sleep") as sleep,
        ):
            ecs_release.wait_for_worker(ecs, "worker", "new")

        sleep.assert_called_once_with(5)
        self.assertEqual(
            ecs.get_waiter.return_value.wait.call_args_list,
            [
                call(cluster="worker", services=["worker"]),
                call(
                    cluster="worker",
                    tasks=["stopping"],
                    WaiterConfig={"Delay": 15, "MaxAttempts": 24},
                ),
            ],
        )

    def test_stage_rolls_the_worker_even_when_the_search_endpoint_is_unchanged(self):
        stage = prepare_stage_search
        steps = Mock()
        boto3 = Mock()
        ecs, scaling, logs = Mock(), Mock(), Mock()
        boto3.client.side_effect = [ecs, scaling, logs]
        scaling.describe_scalable_targets.return_value = {
            "ScalableTargets": [{"MinCapacity": 1}],
        }
        ecs.describe_services.return_value = {
            "services": [{"taskDefinition": "worker:1", "networkConfiguration": {}}],
        }
        container = {
            "environment": [{"name": "STAGE_SEARCH_URL", "value": "same"}],
            "image": "repo@new",
            "command": ["manage", "bootstrap_stage_search"],
        }
        with (
            patch.dict(os.environ, {"ATN_STAGE_IMAGE_DIGEST": "new"}),
            patch.multiple(
                stage,
                boto3=boto3,
                task_container=Mock(return_value=("revision", container)),
                run_migrations=steps.migrate,
                check_task=steps.bootstrap_search,
                wait_for_worker=steps.wait_for_worker,
            ),
            patch.object(stage, "subprocess", Mock(run=steps.release_worker)),
        ):
            stage.main(["release-worker"])

        self.assertEqual(
            [step[0] for step in steps.mock_calls],
            ["migrate", "bootstrap_search", "release_worker", "wait_for_worker"],
        )
