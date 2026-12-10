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
                on_apply = Mock()
                with self.assertRaisesRegex(RuntimeError, message):
                    deploy.apply_plan("Test release", on_apply=on_apply)

                on_apply.assert_not_called()
                pulumi.assert_called_once()
                self.assertEqual(pulumi.call_args.args[0], "preview")

    def test_apply_hook_runs_after_the_branch_check_and_before_up(self):
        operations = Mock()
        operations.pulumi.side_effect = ['{"steps": []}', ""]
        with (
            patch.dict(os.environ, {"RUNNER_TEMP": str(Path.cwd())}),
            patch.object(deploy, "pulumi", operations.pulumi),
            patch.object(deploy, "assert_current_branch", operations.check_branch),
        ):
            deploy.apply_plan("Test release", on_apply=operations.on_apply)

        preview, check_branch, on_apply, up = operations.mock_calls
        self.assertEqual(preview.args[0], "preview")
        self.assertEqual(check_branch, call.check_branch())
        self.assertEqual(on_apply, call.on_apply())
        self.assertEqual(up.args[0], "up")


class ScheduleTests(unittest.TestCase):
    def test_snapshot_disables_a_schedule_without_a_previous_definition(self):
        resources = {"aws:scheduler:ScheduledTasks": {"existing": {}, "new": {}}}
        current = {
            "State": "ENABLED",
            "ScheduleExpression": "cron(40 0 * * ? *)",
            "ScheduleExpressionTimezone": "America/Los_Angeles",
            "Target": {"Input": '{"containerOverrides": []}'},
        }
        missing = subprocess.CalledProcessError(
            254, ["aws"], stderr="(ResourceNotFoundException)"
        )
        with patch.object(deploy, "get_schedule", side_effect=[current, missing]):
            self.assertEqual(
                deploy.snapshot_schedules(resources),
                {
                    "existing": {
                        "state": "ENABLED",
                        "schedule_expression": "cron(40 0 * * ? *)",
                        "schedule_expression_timezone": "America/Los_Angeles",
                        "target_input": '{"containerOverrides": []}',
                    },
                    "new": {"state": "DISABLED"},
                },
            )

    def test_snapshot_rejects_unexpected_aws_errors(self):
        resources = {"aws:scheduler:ScheduledTasks": {"stats": {}}}
        denied = subprocess.CalledProcessError(
            254, ["aws"], stderr="(AccessDeniedException)"
        )
        with patch.object(deploy, "get_schedule", side_effect=denied):
            with self.assertRaises(subprocess.CalledProcessError) as error:
                deploy.snapshot_schedules(resources)

        self.assertIs(error.exception, denied)

    def test_verify_schedules_rejects_candidate_commands_with_the_restored_task(self):
        resources = {"aws:scheduler:ScheduledTasks": {"stats": {}}}
        previous = {
            "stats": {
                "state": "ENABLED",
                "schedule_expression": "cron(40 0 * * ? *)",
                "schedule_expression_timezone": "UTC",
                "target_input": '{"containerOverrides": [{"command": ["manage", "cron"]}]}',
            }
        }
        current = {
            "State": "ENABLED",
            "ScheduleExpression": "cron(40 0 * * ? *)",
            "Target": {
                "EcsParameters": {"TaskDefinitionArn": "restored-task"},
                "Input": '{"containerOverrides": [{"command": ["manage", "import_addon_stats"]}]}',
            },
        }
        with (
            patch.object(
                deploy,
                "pulumi",
                return_value='{"cron_task_definition_arn": "restored-task"}',
            ),
            patch.object(deploy, "verify_task_definition"),
            patch.object(deploy, "get_schedule", return_value=current),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "Unexpected cron timing or input in stats"
            ):
                deploy.verify_schedules(resources, "released-image", True, previous)
            current["Target"]["Input"] = json.dumps(
                json.loads(previous["stats"]["target_input"]), indent=2
            )
            deploy.verify_schedules(resources, "released-image", True, previous)


class ProductionReleaseTests(unittest.TestCase):
    released = "sha256:" + "a" * 64
    candidate = "sha256:" + "b" * 64

    def setUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        config = {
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
        self.resources = config["resources"]
        self.previous_schedules = {
            "update-global-totals": {
                "state": "ENABLED",
                "schedule_expression": "cron(40 0 * * ? *)",
                "schedule_expression_timezone": "UTC",
                "target_input": json.dumps(
                    {
                        "containerOverrides": [
                            {
                                "name": "cron",
                                "command": ["manage", "cron", "update_global_totals"],
                            }
                        ]
                    }
                ),
            }
        }
        config_path = patches.enter_context(patch.object(deploy, "Path"))
        config_path.return_value.read_text.return_value = json.dumps(config)
        patches.enter_context(
            patch.dict(
                os.environ,
                {
                    "APPLY": "true",
                    "RELEASE_IMAGE_DIGEST": self.candidate,
                    "ATN_PROD_ROLLBACK_SCHEDULES": "{}",
                },
            )
        )
        self.operations = Mock()
        functions = {
            name: getattr(self.operations, name)
            for name in (
                "apply_plan",
                "verify_services",
                "check_storage",
                "verify_public_search",
                "verify_schedules",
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
                snapshot_schedules=Mock(return_value=self.previous_schedules),
                aws=Mock(),
                **functions,
            )
        )
        self.operations.verify_public_search.return_value = None
        self.plan_images = []
        self.plan_schedules = []

    def record_plan_image(self, *_args, on_apply=None, **_kwargs):
        self.plan_images.append(os.environ["ATN_PROD_IMAGE_DIGEST"])
        self.plan_schedules.append(
            json.loads(os.environ["ATN_PROD_ROLLBACK_SCHEDULES"])
        )
        if on_apply:
            on_apply()

    def test_rollout_keeps_new_task_definitions_and_services_in_one_plan(self):
        self.operations.apply_plan.side_effect = self.record_plan_image

        deploy.main()

        calls = self.operations.mock_calls
        self.assertEqual(calls[0].args[1:], ("--exclude", deploy.SCHEDULE_TARGET))
        self.assertEqual(calls[1].args[0], self.candidate)
        self.assertEqual(
            calls[2:4], [call.check_storage(), call.verify_public_search()]
        )
        self.assertEqual(calls[4].args[1:], ("--target", deploy.SCHEDULE_TARGET))
        self.assertEqual(
            [step[0] for step in calls],
            [
                "apply_plan",
                "verify_services",
                "check_storage",
                "verify_public_search",
                "apply_plan",
                "verify_schedules",
            ],
        )
        self.assertEqual(self.plan_images, [self.candidate, self.candidate])
        self.assertEqual(self.plan_schedules, [{}, {}])

    def test_failed_combined_apply_restores_released_image_and_cron(self):
        failure = subprocess.CalledProcessError(1, ["pulumi", "up"])

        def fail_first_apply(*args, **kwargs):
            self.record_plan_image(*args, **kwargs)
            if len(self.plan_images) == 1:
                raise failure

        self.operations.apply_plan.side_effect = fail_first_apply

        with self.assertRaises(subprocess.CalledProcessError) as error:
            deploy.main()

        self.assertIs(error.exception, failure)
        calls = self.operations.mock_calls
        self.assertEqual(calls[0].args[1:], ("--exclude", deploy.SCHEDULE_TARGET))
        self.assertEqual(
            calls[1].args[1:],
            (*deploy.RELEASE_TARGETS, "--target", deploy.SCHEDULE_TARGET),
        )
        self.assertEqual(calls[1].kwargs, {"rollback": True})
        self.assertEqual(
            calls[2],
            call.verify_schedules(
                self.resources, self.released, True, self.previous_schedules
            ),
        )
        self.assertEqual(calls[3].args[0], self.released)
        self.assertEqual(self.plan_images, [self.candidate, self.released])
        self.assertEqual(self.plan_schedules, [{}, self.previous_schedules])

    def test_failed_schedule_check_restores_the_previous_schedule_definitions(self):
        failure = RuntimeError("Failed to verify candidate schedules")
        self.operations.apply_plan.side_effect = self.record_plan_image
        self.operations.verify_schedules.side_effect = [failure, None]

        with self.assertRaises(RuntimeError) as error:
            deploy.main()

        self.assertIs(error.exception, failure)
        deploy.snapshot_schedules.assert_called_once_with(self.resources)
        self.assertEqual(
            self.plan_images,
            [self.candidate, self.candidate, self.released],
        )
        self.assertEqual(self.plan_schedules, [{}, {}, self.previous_schedules])
        self.operations.verify_schedules.assert_called_with(
            self.resources, self.released, True, self.previous_schedules
        )

    def test_rejected_plan_ends_before_any_rollback(self):
        self.operations.apply_plan.side_effect = RuntimeError("Superseded release")

        with self.assertRaisesRegex(RuntimeError, "Superseded release"):
            deploy.main()

        self.operations.apply_plan.assert_called_once()
        self.operations.verify_services.assert_not_called()
