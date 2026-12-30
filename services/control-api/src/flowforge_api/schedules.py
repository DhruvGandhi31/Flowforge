"""Keeps one EventBridge schedule per workflow name, following its latest registered version.

Registering a version with ``trigger: {schedule: ...}`` creates or updates the schedule;
registering a newer ``trigger: manual`` version removes it. Schedules are in UTC. The schedule
invokes the trigger Lambda (``schedule_handler``), never the state machine directly, so scheduled
runs go through the same submission code as manual ones.
"""

import json
from typing import Any, Protocol

from botocore.exceptions import ClientError

from flowforge_schema import RegisteredWorkflow, ScheduleTrigger


class ScheduleRejectedError(Exception):
    """The scheduler refused the expression (it passed the schema's shape check)."""


class Schedules(Protocol):
    def sync(self, latest: RegisteredWorkflow) -> None: ...


class NoSchedules:
    """Local use: schedules are validated and registered but never fire."""

    def sync(self, latest: RegisteredWorkflow) -> None:
        return None


class EventBridgeSchedules:
    def __init__(self, client: Any, group: str, target_arn: str, role_arn: str) -> None:  # noqa: ANN401
        self._client = client
        self._group = group
        self._target_arn = target_arn
        self._role_arn = role_arn

    def sync(self, latest: RegisteredWorkflow) -> None:
        trigger = latest.spec.trigger
        if not isinstance(trigger, ScheduleTrigger):
            self._delete(latest.name)
            return
        request = {
            "Name": latest.name,
            "GroupName": self._group,
            "ScheduleExpression": trigger.schedule,
            "ScheduleExpressionTimezone": "UTC",
            "FlexibleTimeWindow": {"Mode": "OFF"},
            "Target": {
                "Arn": self._target_arn,
                "RoleArn": self._role_arn,
                "Input": json.dumps(
                    {
                        "workflow": latest.name,
                        "version": latest.version,
                        "scheduled_time": "<aws.scheduler.scheduled-time>",
                    }
                ),
                "RetryPolicy": {"MaximumRetryAttempts": 3, "MaximumEventAgeInSeconds": 3600},
            },
        }
        try:
            try:
                self._client.update_schedule(**request)
            except ClientError as exc:
                if _code(exc) != "ResourceNotFoundException":
                    raise
                self._client.create_schedule(**request)
        except ClientError as exc:
            if _code(exc) == "ValidationException":
                raise ScheduleRejectedError(trigger.schedule) from None
            raise

    def _delete(self, name: str) -> None:
        try:
            self._client.delete_schedule(Name=name, GroupName=self._group)
        except ClientError as exc:
            if _code(exc) != "ResourceNotFoundException":
                raise


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code"))
