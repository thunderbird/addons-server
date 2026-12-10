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

    def run_stage_release(self, migrate):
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
            "environment": [
                {"name": "STAGE_SEARCH_URL", "value": "same"},
                {"name": "BOOTSTRAP_SAFE", "value": "true"},
                {"name": "ATN_RUN_MIGRATIONS", "value": migrate},
            ],
            "image": "repo@new",
            "command": ["manage", "bootstrap_stage_search"],
        }
        with (
            patch.dict(os.environ, {"ATN_STAGE_IMAGE_DIGEST": "new"}),
            patch.multiple(
                stage,
                boto3=boto3,
                task_container=Mock(return_value=("revision", container)),
                check_task=steps.bootstrap_search,
                wait_for_worker=steps.wait_for_worker,
            ),
            patch.object(stage, "subprocess", Mock(run=steps.release_worker)),
        ):
            stage.main(["release-worker"])

        return steps

    def test_writable_stage_runs_migrations_and_search_in_one_task_before_workers(self):
        steps = self.run_stage_release("true")
        command = steps.bootstrap_search.call_args.args[6]
        self.assertEqual(command[-2:], ["manage", "bootstrap_stage_search"])
        self.assertIn("BOOTSTRAP_SAFE=false", command[2])
        self.assertIn("/var/addons/.schema-migrations.lock", command[2])
        self.assertEqual(
            [step[0] for step in steps.mock_calls],
            ["bootstrap_search", "release_worker", "wait_for_worker"],
        )

    def test_read_only_stage_still_bootstraps_search_and_rolls_workers(self):
        steps = self.run_stage_release("false")
        self.assertEqual(
            steps.bootstrap_search.call_args.args[6],
            ["manage", "bootstrap_stage_search"],
        )
        steps.release_worker.assert_called_once()

    def test_stage_requires_an_explicit_migration_setting(self):
        with self.assertRaisesRegex(RuntimeError, "Unexpected write mode"):
            self.run_stage_release(None)
