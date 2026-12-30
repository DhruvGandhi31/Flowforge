"""Step execution, shared by the local runner and the deployed worker Lambda.

``execute_step`` applies the execution-time rules on both paths: allowlist re-checked, params
re-validated, model budget, wall-clock limit, bounded JSON-serialisable output. ``run_workflow`` is
the local runner (steps in-process, in dependency order). The deployed path runs one step per
Lambda invocation under Step Functions and closes the run with ``finalize_record``. Both are
fail-fast: after a failed step the remaining steps are skipped.
"""

import json
import logging
import threading
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from flowforge_schema import (
    TASK_CATALOGUE,
    RunError,
    RunRecord,
    RunStatus,
    Step,
    StepResult,
    StepStatus,
    TaskName,
    WorkflowSpec,
)
from flowforge_worker.model import (
    Budget,
    ModelBudget,
    ModelBudgetExceededError,
    ModelClient,
    offline_model,
)
from flowforge_worker.tasks import (
    BUILTIN_TASKS,
    Publisher,
    TaskContext,
    TaskError,
    TaskFn,
    offline_publisher,
)

logger = logging.getLogger("flowforge.runner")

# Step Functions caps state payloads at 256 KiB; enforce the same bound locally.
MAX_OUTPUT_BYTES: Final = 256 * 1024


class PolicyViolationError(Exception):
    pass


class StepTimeoutError(Exception):
    pass


class ApprovalRequiredError(Exception):
    pass


def new_run_id() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(UTC)


def new_pending_run(
    spec: WorkflowSpec,
    run_id: str,
    trigger_type: Literal["manual", "schedule"],
    now: datetime | None = None,
    submitted_by: str | None = None,
) -> RunRecord:
    """The record written at submission, before any step runs."""
    now = now or _now()
    return RunRecord(
        run_id=run_id,
        workflow_name=spec.name,
        workflow_version=spec.version,
        spec_digest=spec.digest(),
        trigger_type=trigger_type,
        status=RunStatus.PENDING,
        submitted_by=submitted_by,
        submitted_at=now,
        deadline_at=now + timedelta(seconds=spec.policy.max_runtime_seconds),
        steps=[
            StepResult(step_id=s.id, task=s.task, status=StepStatus.PENDING)
            for s in spec.execution_order()
        ],
    )


def finalize_record(run: RunRecord, failure: str | None, now: datetime | None = None) -> RunRecord:
    """Close a run: derive its terminal status from its steps.

    ``failure`` is the error name reported by the orchestrator (e.g. a Step Functions error) when
    the run ended abnormally. A step still ``running`` never reported back (worker crash or
    Lambda timeout) and is marked failed with that name, as is a step still awaiting approval;
    ``pending`` steps are skipped.
    """
    steps = [_closed_step(s, failure) for s in run.steps]
    first_bad = next((s for s in steps if s.status != StepStatus.SUCCEEDED), None)
    bad_error = first_bad.error if first_bad else None
    if first_bad is None:
        status, error = RunStatus.SUCCEEDED, None
    elif first_bad.status == StepStatus.TIMED_OUT:
        status, error = RunStatus.TIMED_OUT, bad_error
    elif bad_error is not None:
        status, error = RunStatus.FAILED, bad_error
    else:  # only skipped steps: the run ended before any step could fail
        message = "run ended before its steps completed"
        status, error = RunStatus.FAILED, RunError(type=failure or "RunFailed", message=message)
    return run.model_copy(
        update={"status": status, "error": error, "steps": steps, "finished_at": now or _now()}
    )


def _closed_step(step: StepResult, failure: str | None) -> StepResult:
    if step.status == StepStatus.PENDING:
        return step.model_copy(update={"status": StepStatus.SKIPPED})
    if step.status in (StepStatus.RUNNING, StepStatus.AWAITING_APPROVAL):
        waiting = step.status == StepStatus.AWAITING_APPROVAL
        error = RunError(
            type=failure or "StepIncomplete",
            message="step was not approved" if waiting else "step did not report a result",
            step_id=step.step_id,
        )
        return step.model_copy(update={"status": StepStatus.FAILED, "error": error})
    return step


def run_workflow(
    spec: WorkflowSpec,
    *,
    run_id: str | None = None,
    trigger_type: Literal["manual", "schedule"] = "manual",
    tasks: Mapping[TaskName, TaskFn] = BUILTIN_TASKS,
    model: ModelClient = offline_model,
    approve_side_effects: bool = False,
) -> RunRecord:
    run_id = run_id or new_run_id()
    log = {"run_id": run_id, "workflow": spec.name, "workflow_version": spec.version}
    started_at = _now()
    deadline = time.monotonic() + spec.policy.max_runtime_seconds
    budget = ModelBudget(spec.policy.max_model_calls, model)
    outputs: dict[str, dict[str, Any]] = {}
    results: list[StepResult] = []
    failure: StepResult | None = None
    logger.info("run started", extra=log)

    for step in spec.execution_order():
        if failure is not None:
            results.append(StepResult(step_id=step.id, task=step.task, status=StepStatus.SKIPPED))
            continue
        remaining = deadline - time.monotonic()
        result = execute_step(
            spec, step, run_id, outputs, budget, tasks, remaining, approved=approve_side_effects
        )
        logger.info("step finished", extra={**log, "step_id": step.id, "status": result.status})
        results.append(result)
        if result.status == StepStatus.SUCCEEDED and result.output is not None:
            outputs[step.id] = result.output
        else:
            failure = result

    status = _run_status(failure)
    logger.info("run finished", extra={**log, "status": status})
    return RunRecord(
        run_id=run_id,
        workflow_name=spec.name,
        workflow_version=spec.version,
        spec_digest=spec.digest(),
        trigger_type=trigger_type,
        status=status,
        submitted_at=started_at,
        deadline_at=started_at + timedelta(seconds=spec.policy.max_runtime_seconds),
        started_at=started_at,
        finished_at=_now(),
        model_calls=budget.used,
        steps=results,
        error=failure.error if failure else None,
    )


def _run_status(failure: StepResult | None) -> RunStatus:
    if failure is None:
        return RunStatus.SUCCEEDED
    return RunStatus.TIMED_OUT if failure.status == StepStatus.TIMED_OUT else RunStatus.FAILED


def execute_step(
    spec: WorkflowSpec,
    step: Step,
    run_id: str,
    outputs: Mapping[str, Mapping[str, Any]],
    budget: Budget,
    tasks: Mapping[TaskName, TaskFn],
    remaining_seconds: float,
    *,
    approved: bool = False,
    publish: Publisher = offline_publisher,
) -> StepResult:
    """Run one step. ``outputs`` holds at least the outputs of ``step.depends_on``. Never raises."""
    started = _now()
    status = StepStatus.FAILED
    try:
        if TASK_CATALOGUE[step.task].side_effect and not approved:
            raise ApprovalRequiredError(f"task '{step.task}' has a side effect and needs approval")
        output = _execute(spec, step, run_id, outputs, budget, tasks, remaining_seconds, publish)
    except StepTimeoutError as exc:
        status, error = StepStatus.TIMED_OUT, RunError(type="StepTimeoutError", message=str(exc))
    except (
        TaskError,
        ModelBudgetExceededError,
        PolicyViolationError,
        ApprovalRequiredError,
    ) as exc:
        error = RunError(type=type(exc).__name__, message=str(exc))
    except Exception as exc:
        # Unexpected errors may carry input data in their message: record only the type.
        logger.error(
            "step crashed",
            extra={"run_id": run_id, "step_id": step.id, "error": type(exc).__name__},
        )
        error = RunError(type=type(exc).__name__, message="unhandled error in task")
    else:
        return StepResult(
            step_id=step.id,
            task=step.task,
            status=StepStatus.SUCCEEDED,
            started_at=started,
            finished_at=_now(),
            output=output,
        )
    return StepResult(
        step_id=step.id,
        task=step.task,
        status=status,
        started_at=started,
        finished_at=_now(),
        error=error.model_copy(update={"step_id": step.id}),
    )


def _execute(
    spec: WorkflowSpec,
    step: Step,
    run_id: str,
    outputs: Mapping[str, Mapping[str, Any]],
    budget: Budget,
    tasks: Mapping[TaskName, TaskFn],
    remaining_seconds: float,
    publish: Publisher,
) -> dict[str, Any]:
    # Defence in depth: the validator already enforced this, but the runner does not trust it.
    if step.task not in spec.policy.allowed_tasks:
        raise PolicyViolationError(f"task '{step.task}' is not in the workflow allowlist")
    fn = tasks.get(step.task)
    if fn is None:
        raise PolicyViolationError(f"no implementation registered for task '{step.task}'")
    if remaining_seconds <= 0:
        raise StepTimeoutError(f"max_runtime_seconds ({spec.policy.max_runtime_seconds}) exceeded")
    ctx = TaskContext(
        run_id=run_id,
        step=step,
        params=TASK_CATALOGUE[step.task].params_model.model_validate(step.params),
        inputs={dep: outputs[dep] for dep in step.depends_on},
        budget=budget,
        publish=publish,
    )
    output = _call_with_timeout(fn, ctx, remaining_seconds, spec.policy.max_runtime_seconds)
    return _checked_output(output)


def _call_with_timeout(fn: TaskFn, ctx: TaskContext, timeout: float, limit: int) -> dict[str, Any]:
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = fn(ctx)
        except BaseException as exc:  # re-raised in the caller's thread
            box["error"] = exc

    # Daemon thread: a hung task cannot be killed in-process, but it must not block exit.
    thread = threading.Thread(target=target, name=f"task-{ctx.step.id}", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise StepTimeoutError(f"max_runtime_seconds ({limit}) exceeded")
    if "error" in box:
        raise box["error"]
    value: dict[str, Any] = box["value"]
    return value


def _checked_output(output: object) -> dict[str, Any]:
    if not isinstance(output, dict):
        raise TaskError("task output must be a JSON object")
    try:
        encoded = json.dumps(output)
    except (TypeError, ValueError):
        raise TaskError("task output is not JSON-serialisable") from None
    if len(encoded.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise TaskError(f"task output exceeds {MAX_OUTPUT_BYTES} bytes")
    copied: dict[str, Any] = json.loads(encoded)  # plain copy: downstream cannot mutate upstream
    return copied
