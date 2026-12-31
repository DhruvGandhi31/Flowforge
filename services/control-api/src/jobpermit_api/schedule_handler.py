"""Schedule trigger Lambda: EventBridge Scheduler -> this -> run record + execution.

Scheduler delivers at least once. The scheduled time is the idempotency key, so a repeated
delivery finds the run that the first one created.
"""

import logging
from functools import cache
from typing import Any

import boto3
from pydantic import BaseModel, ConfigDict, Field

from jobpermit_api.executor import Executor, StepFunctionsExecutor
from jobpermit_api.store import Store
from jobpermit_api.submission import submit
from jobpermit_schema import WorkflowName
from jobpermit_worker.settings import Settings
from jobpermit_worker.store import DynamoStore

logger = logging.getLogger("jobpermit.schedule")


class ScheduleEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workflow: WorkflowName
    version: int = Field(ge=1)
    scheduled_time: str = Field(min_length=1, max_length=64)


@cache
def _resources() -> tuple[Store, Executor]:
    settings = Settings.from_env()
    if not settings.state_machine_arn:
        raise RuntimeError("missing environment variable JOBPERMIT_STATE_MACHINE_ARN")
    store = DynamoStore.from_settings(settings)
    client = boto3.client("stepfunctions")
    return store, StepFunctionsExecutor(client, settings.state_machine_arn, store)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:  # noqa: ANN401 - Lambda
    store, executor = _resources()
    return trigger(ScheduleEvent.model_validate(event), store, executor)


def trigger(event: ScheduleEvent, store: Store, executor: Executor) -> dict[str, Any]:
    workflow = store.get_workflow(event.workflow, event.version)
    if workflow is None:
        raise LookupError(f"workflow {event.workflow} version {event.version} not found")
    key = f"{event.workflow}:{event.version}:{event.scheduled_time}"
    run, created = submit(store, executor, workflow, "schedule", key=key)
    logger.info(
        "scheduled run submitted" if created else "duplicate schedule delivery",
        extra={"run_id": run.run_id, "workflow": run.workflow_name, "status": run.status},
    )
    return {"run_id": run.run_id, "created": created}
