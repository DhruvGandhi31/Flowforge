"""Idempotent run submission, shared by ``POST /runs`` and the schedule trigger.

The run id is derived from the idempotency key, so the store's insert-only ``create_run`` is the
deduplication: a repeated key finds the existing run instead of creating a second one. Without a
key every submission is a new run.
"""

import json
import uuid
from typing import Final, Literal

from jobpermit_api.executor import Executor
from jobpermit_api.store import RunExistsError, Store
from jobpermit_schema import RegisteredWorkflow, RunRecord, RunStatus
from jobpermit_worker.runner import new_pending_run, new_run_id

_NAMESPACE: Final = uuid.UUID("6f0f3c0e-5a0b-4b53-9d5e-0f7a4b0c1d2e")

TriggerType = Literal["manual", "schedule"]


class IdempotencyConflictError(Exception):
    """The key was already used for a different payload."""


def run_id_for(trigger_type: TriggerType, caller: str | None, key: str) -> str:
    """Keys are scoped per trigger and caller, so callers cannot collide with each other."""
    return str(uuid.uuid5(_NAMESPACE, json.dumps([trigger_type, caller, key])))


def submit(
    store: Store,
    executor: Executor,
    workflow: RegisteredWorkflow,
    trigger_type: TriggerType,
    *,
    key: str | None = None,
    caller: str | None = None,
) -> tuple[RunRecord, bool]:
    """Returns (run, created)."""
    run_id = run_id_for(trigger_type, caller, key) if key else new_run_id()
    run = new_pending_run(workflow.spec, run_id, trigger_type, submitted_by=caller)
    try:
        store.create_run(run)
    except RunExistsError:
        existing = store.get_run(run_id, consistent=True)
        if existing is None:
            raise
        if (existing.workflow_name, existing.workflow_version) != (workflow.name, workflow.version):
            raise IdempotencyConflictError(
                "idempotency key was already used with a different payload"
            ) from None
        if existing.status == RunStatus.PENDING:  # the first request may have died before starting
            executor.ensure_started(existing)
        return existing, False
    return executor.start(workflow.spec, run), True
