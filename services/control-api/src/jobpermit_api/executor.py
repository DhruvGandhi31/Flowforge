"""How a submitted run gets executed.

The API has already stored the ``pending`` run record when ``start`` is called.
- ``LocalExecutor`` runs the workflow in-process and saves the finished record (local, tests).
- ``StepFunctionsExecutor`` starts the shared state machine with the run id as the execution
  name; the worker Lambda updates the record from then on. Execution names are unique per state
  machine, so the same run cannot be started twice. ``decide`` records an approver's decision
  and then resumes (or fails) the waiting execution with its callback token.
"""

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from botocore.exceptions import ClientError

from jobpermit_api.store import InMemoryStore
from jobpermit_schema import (
    TASK_CATALOGUE,
    TERMINAL_RUN_STATUSES,
    RunRecord,
    StepStatus,
    TaskName,
    WorkflowSpec,
)
from jobpermit_worker.runner import finalize_record, run_workflow
from jobpermit_worker.store import ApprovalStateError, DynamoStore
from jobpermit_worker.tasks import BUILTIN_TASKS, TaskFn

logger = logging.getLogger("jobpermit.api")


Decision = Literal["approve", "reject"]
# The execution already moved on: the callback was delivered earlier, or it timed out.
CALLBACK_GONE = frozenset({"TaskTimedOut", "TaskDoesNotExist", "InvalidToken"})


class ResumeError(Exception):
    """The decision is stored, but the execution could not be told. Repeating it is safe."""


class Executor(Protocol):
    def start(self, spec: WorkflowSpec, run: RunRecord) -> RunRecord: ...
    def ensure_started(self, run: RunRecord) -> None: ...
    def decide(self, run: RunRecord, index: int, decision: Decision, approver: str) -> None: ...


class LocalExecutor:
    def __init__(
        self, store: InMemoryStore, tasks: Mapping[TaskName, TaskFn] = BUILTIN_TASKS
    ) -> None:
        self._store = store
        self._tasks = tasks

    def start(self, spec: WorkflowSpec, run: RunRecord) -> RunRecord:
        finished = run_workflow(
            spec, run_id=run.run_id, trigger_type=run.trigger_type, tasks=self._tasks
        )
        finished = finished.model_copy(update={"submitted_at": run.submitted_at})
        self._store.put_run(finished)
        return finished

    def ensure_started(self, run: RunRecord) -> None:
        return None  # runs finish inside the request that created them

    def decide(self, run: RunRecord, index: int, decision: Decision, approver: str) -> None:
        raise ApprovalStateError("step is not awaiting approval")  # local runs never wait


class StepFunctionsExecutor:
    def __init__(self, client: Any, state_machine_arn: str, store: DynamoStore) -> None:  # noqa: ANN401
        self._client = client
        self._arn = state_machine_arn
        self._store = store

    def start(self, spec: WorkflowSpec, run: RunRecord) -> RunRecord:
        error = self._start(run)
        if error is not None:
            failed = finalize_record(run, "StartExecutionFailed")
            self._store.save_final(failed)
            return failed
        return run

    def ensure_started(self, run: RunRecord) -> None:
        """For a repeated submission. Never closes the run: the first start may have worked."""
        self._start(run)

    def _start(self, run: RunRecord) -> str | None:
        """Returns an error code, or None if the execution exists."""
        steps = [
            {"step_id": s.step_id, "needs_approval": TASK_CATALOGUE[s.task].side_effect}
            for s in run.steps
        ]
        payload = json.dumps({"run_id": run.run_id, "steps": steps})
        try:
            self._client.start_execution(stateMachineArn=self._arn, name=run.run_id, input=payload)
        except ClientError as exc:
            code = _code(exc)
            if code == "ExecutionAlreadyExists":
                return None
            logger.error("start_execution failed", extra={"run_id": run.run_id, "error": code})
            return code
        return None

    def decide(self, run: RunRecord, index: int, decision: Decision, approver: str) -> None:
        step = run.steps[index]
        if step.status == StepStatus.AWAITING_APPROVAL:
            self._store.decide_approval(run, index, decision, approver, datetime.now(UTC))
        elif (
            run.status in TERMINAL_RUN_STATUSES
            or step.approval is None
            or (step.approval.decision, step.approval.decided_by) != (decision, approver)
        ):
            raise ApprovalStateError("step is not awaiting approval")
        # else: the same decision again, in case the callback below failed the first time
        self._resume(run.run_id, decision)

    def _resume(self, run_id: str, decision: Decision) -> None:
        token = self._store.approval_token(run_id)
        try:
            if decision == "approve":
                self._client.send_task_success(taskToken=token, output='{"decision":"approve"}')
            else:
                self._client.send_task_failure(taskToken=token, error="ApprovalRejected")
        except ClientError as exc:
            code = _code(exc)
            logger.warning("approval callback failed", extra={"run_id": run_id, "error": code})
            if code not in CALLBACK_GONE:
                raise ResumeError(code) from None


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", "ClientError"))
