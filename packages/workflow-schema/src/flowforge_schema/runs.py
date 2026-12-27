"""Run record models shared by the runner and the control API."""

from datetime import datetime
from enum import StrEnum
from typing import Any, Final, Literal

from pydantic import BaseModel

from flowforge_schema.tasks import TaskName


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


TERMINAL_RUN_STATUSES: Final = frozenset(
    {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.TIMED_OUT}
)


class StepStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    SKIPPED = "skipped"


class RunError(BaseModel):
    type: str
    message: str
    step_id: str | None = None


class StepResult(BaseModel):
    step_id: str
    task: TaskName
    status: StepStatus
    started_at: datetime | None = None
    finished_at: datetime | None = None
    output: dict[str, Any] | None = None  # inline (local runner)
    artefact_key: str | None = None  # S3 key of the output (deployed runs)
    error: RunError | None = None


class RunRecord(BaseModel):
    run_id: str
    workflow_name: str
    workflow_version: int
    spec_digest: str
    trigger_type: Literal["manual", "schedule"]
    status: RunStatus
    submitted_at: datetime
    deadline_at: datetime | None = None  # submitted_at + policy.max_runtime_seconds
    started_at: datetime | None = None
    finished_at: datetime | None = None
    model_calls: int = 0
    steps: list[StepResult]
    error: RunError | None = None
