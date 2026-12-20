"""How a submitted run gets executed.

The API has already stored the ``pending`` run record when ``start`` is called.
- ``LocalExecutor`` runs the workflow in-process and saves the finished record (local, tests).
- ``StepFunctionsExecutor`` starts the shared state machine with the run id as the execution
  name; the worker Lambda updates the record from then on. Execution names are unique per state
  machine, so the same run cannot be started twice.
"""

import json
import logging
from collections.abc import Mapping
from typing import Any, Protocol

from botocore.exceptions import ClientError

from flowforge_api.store import InMemoryStore
from flowforge_schema import RunRecord, TaskName, WorkflowSpec
from flowforge_worker.runner import finalize_record, run_workflow
from flowforge_worker.store import DynamoStore
from flowforge_worker.tasks import BUILTIN_TASKS, TaskFn

logger = logging.getLogger("flowforge.api")


class Executor(Protocol):
    def start(self, spec: WorkflowSpec, run: RunRecord) -> RunRecord: ...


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


class StepFunctionsExecutor:
    def __init__(self, client: Any, state_machine_arn: str, store: DynamoStore) -> None:  # noqa: ANN401
        self._client = client
        self._arn = state_machine_arn
        self._store = store

    def start(self, spec: WorkflowSpec, run: RunRecord) -> RunRecord:
        payload = {"run_id": run.run_id, "step_ids": [s.step_id for s in run.steps]}
        try:
            self._client.start_execution(
                stateMachineArn=self._arn, name=run.run_id, input=json.dumps(payload)
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "ClientError")
            logger.error("start_execution failed", extra={"run_id": run.run_id, "error": code})
            failed = finalize_record(run, "StartExecutionFailed")
            self._store.save_final(failed)
            return failed
        return run
