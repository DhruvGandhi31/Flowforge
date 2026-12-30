"""Worker Lambda: runs one step, records an approval request, or closes a run. Invoked by the
state machine, and by EventBridge to finalize a run whose execution ended abnormally.

``run_step``: load the run and its pinned spec (digest must match), claim the step with a
conditional write, read upstream outputs from S3, execute with the same ``execute_step`` as the
local runner, write the output to S3, record the result. A duplicate delivery of a step that
already finished returns the stored status without running it again. A transient failure raises
``TransientTaskError`` so that Step Functions retries with backoff; the last attempt records it.

``request_approval``: store the callback token of a side-effecting step and mark it as waiting.
The control API sends the token back once an approver decides.

``finalize``: derive the terminal status from the step records and write it once.
"""

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import cache
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from flowforge_schema import (
    RunError,
    RunRecord,
    StepResult,
    StepStatus,
    TaskName,
    WorkflowSpec,
)
from flowforge_worker.model import ModelClient, offline_model
from flowforge_worker.runner import execute_step, finalize_record
from flowforge_worker.settings import Settings
from flowforge_worker.store import ArtefactStore, DynamoBudget, DynamoStore, StepStateError
from flowforge_worker.tasks import BUILTIN_TASKS, TaskFn, TransientTaskError

logger = logging.getLogger("flowforge.worker")

# Return before Lambda's own timeout so the result is recorded instead of lost.
LAMBDA_SAFETY_SECONDS: Final = 5.0
# Must match MaxAttempts (retries after the first try) in state_machine.asl.json.
MAX_RETRIES: Final = 3
TERMINAL_STEP: Final = frozenset({StepStatus.SUCCEEDED, StepStatus.FAILED, StepStatus.TIMED_OUT})


RETRYABLE: Final = frozenset({"TransientTaskError", "ArtefactReadError", "ArtefactWriteError"})


class DuplicateDeliveryError(Exception):
    """The step is already running in another invocation."""


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(min_length=1, max_length=64)


class RunStepEvent(_Event):
    action: Literal["run_step"]
    step_id: str = Field(min_length=1, max_length=63)
    retry_count: int = Field(default=0, ge=0)  # $$.State.RetryCount


class RequestApprovalEvent(_Event):
    action: Literal["request_approval"]
    step_id: str = Field(min_length=1, max_length=63)
    task_token: str = Field(min_length=1, max_length=2048, repr=False)


class FinalizeEvent(_Event):
    action: Literal["finalize"]
    failure: dict[str, Any] | None = None  # Step Functions error object {Error, Cause}, if any


_EVENT: TypeAdapter[RunStepEvent | RequestApprovalEvent | FinalizeEvent] = TypeAdapter(
    Annotated[RunStepEvent | RequestApprovalEvent | FinalizeEvent, Field(discriminator="action")]
)


@cache
def _resources() -> tuple[DynamoStore, ArtefactStore]:
    settings = Settings.from_env()
    return DynamoStore.from_settings(settings), ArtefactStore.from_settings(settings)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:  # noqa: ANN401 - Lambda
    parsed = _EVENT.validate_python(event)
    store, artefacts = _resources()
    if isinstance(parsed, RunStepEvent):
        remaining = context.get_remaining_time_in_millis() / 1000 - LAMBDA_SAFETY_SECONDS
        return run_step(
            parsed.run_id,
            parsed.step_id,
            store,
            artefacts,
            remaining,
            retry_count=parsed.retry_count,
        )
    if isinstance(parsed, RequestApprovalEvent):
        return request_approval(parsed.run_id, parsed.step_id, parsed.task_token, store)
    return finalize(parsed.run_id, parsed.failure, store)


def run_step(
    run_id: str,
    step_id: str,
    store: DynamoStore,
    artefacts: ArtefactStore,
    lambda_seconds_left: float,
    tasks: Mapping[TaskName, TaskFn] = BUILTIN_TASKS,
    model: ModelClient = offline_model,
    retry_count: int = 0,
) -> dict[str, Any]:
    run, index = _load(store, run_id, step_id)
    attempt = retry_count + 1
    log = {"run_id": run_id, "workflow": run.workflow_name, "step_id": step_id}

    try:
        store.claim_step(run_id, index, datetime.now(UTC), attempt)
    except StepStateError:
        return _duplicate(store, run_id, index, log)

    spec = _pinned_spec(store, run)
    if spec is None:
        error = RunError(type="SpecDigestMismatch", message="registered spec does not match run")
        result = _failed(run.steps[index], error)
    else:
        result = _execute(spec, run, step_id, store, artefacts, lambda_seconds_left, tasks, model)
    if result.error and result.error.type in RETRYABLE and retry_count < MAX_RETRIES:
        logger.warning("step will be retried", extra={**log, "attempt": attempt})
        raise TransientTaskError(result.error.message)
    result = result.model_copy(update={"attempts": attempt, "approval": run.steps[index].approval})
    store.finish_step(run_id, index, result)
    logger.info("step finished", extra={**log, "status": result.status})
    return {"step_id": step_id, "status": result.status.value}


def request_approval(
    run_id: str, step_id: str, task_token: str, store: DynamoStore
) -> dict[str, Any]:
    run, index = _load(store, run_id, step_id)
    store.request_approval(run_id, index, task_token, datetime.now(UTC))
    logger.info(
        "approval requested",
        extra={"run_id": run_id, "workflow": run.workflow_name, "step_id": step_id},
    )
    return {"step_id": step_id, "status": "awaiting_approval"}


def _load(store: DynamoStore, run_id: str, step_id: str) -> tuple[RunRecord, int]:
    run = store.get_run(run_id, consistent=True)
    if run is None:
        raise LookupError(f"run {run_id} not found")
    index = next((i for i, s in enumerate(run.steps) if s.step_id == step_id), None)
    if index is None:
        raise LookupError(f"run {run_id} has no step {step_id}")
    return run, index


def _execute(
    spec: WorkflowSpec,
    run: RunRecord,
    step_id: str,
    store: DynamoStore,
    artefacts: ArtefactStore,
    lambda_seconds_left: float,
    tasks: Mapping[TaskName, TaskFn],
    model: ModelClient,
) -> StepResult:
    step = next(s for s in spec.steps if s.id == step_id)
    placeholder = StepResult(step_id=step.id, task=step.task, status=StepStatus.RUNNING)
    approval = next(s.approval for s in run.steps if s.step_id == step_id)
    try:
        inputs = {dep: artefacts.read(run.run_id, dep) for dep in step.depends_on}
    except TransientTaskError as exc:
        return _failed(placeholder, RunError(type="ArtefactReadError", message=str(exc)))
    deadline = run.deadline_at or datetime.now(UTC)
    seconds = min((deadline - datetime.now(UTC)).total_seconds(), lambda_seconds_left)
    budget = DynamoBudget(store, run.run_id, spec.policy.max_model_calls, model)
    result = execute_step(
        spec,
        step,
        run.run_id,
        inputs,
        budget,
        tasks,
        seconds,
        approved=approval is not None and approval.decision == "approve",
        publish=artefacts.publish,
    )
    if result.status == StepStatus.SUCCEEDED and result.output is not None:
        try:
            key = artefacts.write(run.run_id, step.id, result.output)
        except TransientTaskError as exc:
            return _failed(placeholder, RunError(type="ArtefactWriteError", message=str(exc)))
        result = result.model_copy(update={"output": None, "artefact_key": key})
    return result


def _pinned_spec(store: DynamoStore, run: RunRecord) -> WorkflowSpec | None:
    registered = store.get_workflow(run.workflow_name, run.workflow_version, consistent=True)
    if registered is None or registered.spec.digest() != run.spec_digest:
        return None
    return registered.spec


def _failed(step: StepResult, error: RunError) -> StepResult:
    now = datetime.now(UTC)
    return step.model_copy(
        update={
            "status": StepStatus.FAILED,
            "started_at": step.started_at or now,
            "finished_at": now,
            "error": error.model_copy(update={"step_id": step.step_id}),
        }
    )


def _duplicate(store: DynamoStore, run_id: str, index: int, log: dict[str, str]) -> dict[str, Any]:
    current = store.get_run(run_id, consistent=True)
    step = current.steps[index] if current else None
    logger.warning(
        "duplicate step delivery", extra={**log, "status": step.status if step else None}
    )
    if step is not None and step.status in TERMINAL_STEP:
        return {"step_id": step.step_id, "status": step.status.value, "duplicate": True}
    raise DuplicateDeliveryError(f"run {run_id}: step is not claimable")


def finalize(run_id: str, failure: dict[str, Any] | None, store: DynamoStore) -> dict[str, Any]:
    run = store.get_run(run_id, consistent=True)
    if run is None:
        raise LookupError(f"run {run_id} not found")
    error_name = str(failure.get("Error"))[:128] if failure else None  # Cause is not recorded
    final = finalize_record(run, error_name)
    if not store.save_final(final):
        stored = store.get_run(run_id, consistent=True)
        final = stored or final
    logger.info(
        "run finished",
        extra={"run_id": run_id, "workflow": run.workflow_name, "status": final.status},
    )
    return {"run_id": run_id, "status": final.status.value}
