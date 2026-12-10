"""Test the order of production deployment phases without AWS credentials."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, call, patch

from infra.scripts import deploy_production as deploy


class ApplyPlanTests(unittest.TestCase):
    def test_preflight_failures_stop_before_starting_an_apply(self):
        removed_listener = {
            "op": "delete",
            "urn": f"{deploy.URN}aws:lb/listenerRule:ListenerRule::{deploy.PREFIX}test",
        }
        for steps, message in (
            ([removed_listener], "Unexpected plan operation"),
            ([], "Superseded release"),
        ):
            with (
                self.subTest(message=message),
                patch.dict(os.environ, {"RUNNER_TEMP": str(Path.cwd())}),
                patch.object(
                    deploy, "pulumi", return_value=json.dumps({"steps": steps})
                ) as pulumi,
                patch.object(
                    deploy,
                    "assert_current_branch",
                    side_effect=RuntimeError("Superseded release"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, message):
                    deploy.apply_plan("Test release")

                pulumi.assert_called_once()
                self.assertEqual(pulumi.call_args.args[0], "preview")

    def test_branch_check_runs_between_preview_and_up(self):
        operations = Mock()
        operations.pulumi.side_effect = ['{"steps": []}', ""]
        with (
            patch.dict(os.environ, {"RUNNER_TEMP": str(Path.cwd())}),
            patch.object(deploy, "pulumi", operations.pulumi),
            patch.object(deploy, "assert_current_branch", operations.check_branch),
        ):
            deploy.apply_plan("Test release")

        preview, check_branch, up = operations.mock_calls
        self.assertEqual(preview.args[0], "preview")
        self.assertEqual(check_branch, call.check_branch())
        self.assertEqual(up.args[0], "up")


class ScheduleTests(unittest.TestCase):
    def test_maintenance_check_skips_missing_and_disabled_schedules(self):
        missing = subprocess.CalledProcessError(
            254, ["aws"], stderr="(ResourceNotFoundException)"
        )
        with patch.object(
            deploy, "get_schedule", side_effect=[missing, {"State": "DISABLED"}]
        ):
            self.assertFalse(deploy.any_schedule_enabled(["new", "paused"]))

    def test_maintenance_check_surfaces_unexpected_aws_errors(self):
        denied = subprocess.CalledProcessError(
            254, ["aws"], stderr="(AccessDeniedException)"
        )
        with patch.object(deploy, "get_schedule", side_effect=denied):
            with self.assertRaises(subprocess.CalledProcessError) as error:
                deploy.any_schedule_enabled(["stats"])

        self.assertIs(error.exception, denied)


class ProductionTaskTests(unittest.TestCase):
    def test_writable_release_checks_storage_before_migrating_in_one_task(self):
        ecs, logs = Mock(), Mock()
        image = f"{deploy.REGISTRY}/{deploy.PROD_REPO}@candidate"
        ecs.describe_task_definition.return_value = {
            "taskDefinition": {
                "taskDefinitionArn": "cron:2",
                "containerDefinitions": [
                    {
                        "name": "cron",
                        "image": image,
                        "environment": [{"name": "READ_ONLY", "value": "false"}],
                    }
                ],
                "volumes": [
                    {
                        "efsVolumeConfiguration": {
                            "authorizationConfig": {"iam": "ENABLED"}
                        }
                    }
                ],
            }
        }
        with (
            patch("boto3.client", side_effect=[ecs, logs]),
            patch.object(
                deploy, "cron_task_configuration", return_value=("cron:2", {})
            ),
            patch.object(deploy, "check_task") as check_task,
        ):
            deploy.check_storage("candidate", migrate=True)

        check_task.assert_called_once()
        command = check_task.call_args.args[6]
        self.assertTrue(command[2].startswith('python3 -c "$1" && flock '))
        self.assertIn("/var/addons/shared_storage/.schema-migrations.lock", command[2])
        self.assertIs(command[-1], deploy.STORAGE_CHECK)
        self.assertFalse(check_task.call_args.kwargs["stop_on_timeout"])


class ProductionReleaseTests(unittest.TestCase):
    released = "sha256:" + "a" * 64
    candidate = "sha256:" + "b" * 64

    def setUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        self.config = {
            "deployment": {
                "servicesEnabled": True,
                "workersEnabled": True,
                "writable": True,
                "schedulesEnabled": True,
            },
            "resources": {
                "tb:autoscale:EcsServiceAutoscaler": {"web": {"min_capacity": 2}},
                "aws:ecs:Service": {"search": {"desired_count": 2}},
                "aws:scheduler:ScheduledTasks": {"update-global-totals": {}},
            },
        }
        self.resources = self.config["resources"]
        config_path = patches.enter_context(patch.object(deploy, "Path"))
        config_path.return_value.read_text.side_effect = lambda: json.dumps(self.config)
        patches.enter_context(
            patch.dict(
                os.environ,
                {
                    "APPLY": "true",
                    "RELEASE_IMAGE_DIGEST": self.candidate,
                },
            )
        )
        self.operations = Mock()
        functions = {
            name: getattr(self.operations, name)
            for name in (
                "apply_plan",
                "verify_worker",
                "verify_services",
                "check_storage",
                "verify_public_search",
                "verify_schedules",
                "aws",
            )
        }
        patches.enter_context(
            patch.multiple(
                deploy,
                check_app_secrets=Mock(),
                read_released_image=Mock(return_value=self.released),
                check_image=Mock(),
                pulumi=Mock(),
                services_below_minimum=Mock(return_value=[]),
                **functions,
            )
        )
        self.operations.verify_public_search.return_value = None
        self.plan_images = []
        self.operations.apply_plan.side_effect = self.record_plan_image

    def record_plan_image(self, *_args, **_kwargs):
        self.plan_images.append(os.environ["ATN_PROD_IMAGE_DIGEST"])

    def test_preview_uses_the_released_image(self):
        with patch.dict(os.environ, {"APPLY": "false", "RELEASE_IMAGE_DIGEST": ""}):
            deploy.main()

        deploy.check_image.assert_called_once_with(self.released)
        self.operations.apply_plan.assert_called_once_with(
            "Production infrastructure preview", apply=False
        )
        self.assertEqual(self.plan_images, [self.released])
        self.operations.aws.assert_not_called()

    def test_migrations_and_workers_precede_web_and_schedules(self):
        deploy.main()

        deploy.check_image.assert_called_once_with(self.candidate)
        calls = self.operations.mock_calls
        self.assertIn(deploy.SERVICE_TARGET, calls[0].args)
        self.assertEqual(
            calls[1:5],
            [
                call.check_storage(self.candidate, migrate=True),
                call.apply_plan(
                    "Production Celery workers", "--target", deploy.WORKER_TARGET
                ),
                call.verify_worker(self.candidate),
                call.apply_plan(
                    "Production application and infrastructure",
                    "--exclude",
                    deploy.SCHEDULE_TARGET,
                ),
            ],
        )
        self.assertEqual(calls[7].args[1:], ("--target", deploy.SCHEDULE_TARGET))
        self.assertEqual(
            [step[0] for step in calls],
            [
                "apply_plan",
                "check_storage",
                "apply_plan",
                "verify_worker",
                "apply_plan",
                "verify_services",
                "verify_public_search",
                "apply_plan",
                "verify_schedules",
                "aws",
            ],
        )
        self.assertEqual(self.plan_images, [self.candidate] * 4)
        self.operations.aws.assert_called_once_with(
            "ssm",
            "put-parameter",
            "--name",
            deploy.PARAMETER,
            "--type",
            "String",
            "--value",
            self.candidate,
            "--overwrite",
        )

    def test_failed_preparation_stops_the_release(self):
        failure = subprocess.CalledProcessError(1, ["pulumi", "up"])
        self.operations.apply_plan.side_effect = failure

        with self.assertRaises(subprocess.CalledProcessError) as error:
            deploy.main()

        self.assertIs(error.exception, failure)
        self.operations.apply_plan.assert_called_once()
        self.operations.check_storage.assert_not_called()
        self.operations.verify_services.assert_not_called()

    def test_migration_failure_blocks_worker_and_web_releases(self):
        self.operations.check_storage.side_effect = RuntimeError("Migration failed")

        with self.assertRaisesRegex(RuntimeError, "Migration failed"):
            deploy.main()

        self.operations.apply_plan.assert_called_once()
        self.operations.verify_worker.assert_not_called()

    def test_unready_workers_block_web_and_schedules(self):
        self.operations.verify_worker.side_effect = RuntimeError("Workers not ready")

        with self.assertRaisesRegex(RuntimeError, "Workers not ready"):
            deploy.main()

        self.assertEqual(self.operations.apply_plan.call_count, 2)
        self.operations.verify_services.assert_not_called()
        self.operations.verify_schedules.assert_not_called()

    def test_read_only_release_skips_database_migrations_and_worker_barrier(self):
        self.config["deployment"].update(
            writable=False, workersEnabled=False, schedulesEnabled=False
        )

        with patch.object(deploy, "any_schedule_enabled", return_value=False):
            deploy.main()

        self.operations.check_storage.assert_called_once_with(
            self.candidate, migrate=False
        )
        self.operations.verify_worker.assert_not_called()
        self.assertEqual(self.plan_images, [self.candidate] * 2)

    def test_failed_schedule_check_leaves_the_released_digest_unmodified(self):
        failure = RuntimeError("Failed to verify candidate schedules")
        self.operations.verify_schedules.side_effect = failure

        with self.assertRaises(RuntimeError) as error:
            deploy.main()

        self.assertIs(error.exception, failure)
        self.assertEqual(self.plan_images, [self.candidate] * 4)
        self.operations.verify_services.assert_called_once()
        self.operations.aws.assert_not_called()

    def test_maintenance_pauses_schedules_before_deploying_the_candidate(self):
        self.config["deployment"].update(workersEnabled=False, schedulesEnabled=False)

        with patch.object(deploy, "get_schedule", return_value={"State": "ENABLED"}):
            deploy.main()

        self.assertEqual(
            self.operations.mock_calls[:2],
            [
                call.apply_plan(
                    "Pause production schedules", "--target", deploy.SCHEDULE_TARGET
                ),
                call.verify_schedules(self.resources, self.released, enabled=False),
            ],
        )
        self.assertEqual(self.plan_images, [self.released, *([self.candidate] * 3)])
