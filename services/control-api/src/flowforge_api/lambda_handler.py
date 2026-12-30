"""Control API Lambda entry point (API Gateway HTTP API -> Mangum -> FastAPI).

Built once per execution environment: DynamoDB store, Step Functions executor, EventBridge
schedules, approver allowlist. Settings come from the environment variables Terraform sets.
"""

import boto3
from mangum import Mangum

from flowforge_api.app import create_app
from flowforge_api.executor import StepFunctionsExecutor
from flowforge_api.schedules import EventBridgeSchedules
from flowforge_worker.settings import Settings
from flowforge_worker.store import DynamoStore

_settings = Settings.from_env()
if not (
    _settings.state_machine_arn
    and _settings.schedule_group
    and _settings.schedule_target_arn
    and _settings.schedule_role_arn
):
    raise RuntimeError("missing FLOWFORGE_STATE_MACHINE_ARN or FLOWFORGE_SCHEDULE_* variables")
_store = DynamoStore.from_settings(_settings)
_executor = StepFunctionsExecutor(
    boto3.client("stepfunctions"), _settings.state_machine_arn, _store
)

_schedules = EventBridgeSchedules(
    boto3.client("scheduler"),
    _settings.schedule_group,
    _settings.schedule_target_arn,
    _settings.schedule_role_arn,
)

handler = Mangum(
    create_app(_store, _executor, _schedules, approvers=_settings.approver_arns), lifespan="off"
)
