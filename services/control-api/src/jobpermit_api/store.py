"""Store interface used by the API, and the in-memory store for local runs and tests.

The deployed store is ``jobpermit_worker.store.DynamoStore``; both satisfy ``Store``. Writes here
mirror DynamoDB's conditional puts: a registered version is never overwritten and a run id is
created once.
"""

import threading
from typing import Protocol

from jobpermit_schema import RegisteredWorkflow, RunRecord
from jobpermit_worker.store import RunExistsError, VersionConflictError

__all__ = ["InMemoryStore", "RunExistsError", "Store", "VersionConflictError"]


class Store(Protocol):
    def put_workflow(self, workflow: RegisteredWorkflow) -> tuple[RegisteredWorkflow, bool]: ...
    def get_workflow(self, name: str, version: int) -> RegisteredWorkflow | None: ...
    def latest_workflow(self, name: str) -> RegisteredWorkflow | None: ...
    def list_workflows(self) -> list[RegisteredWorkflow]: ...
    def create_run(self, run: RunRecord) -> None: ...
    def get_run(self, run_id: str, consistent: bool = False) -> RunRecord | None: ...
    def list_runs(self, workflow: str | None = None, limit: int = 50) -> list[RunRecord]: ...


class InMemoryStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workflows: dict[tuple[str, int], RegisteredWorkflow] = {}
        self._runs: dict[str, RunRecord] = {}

    def put_workflow(self, workflow: RegisteredWorkflow) -> tuple[RegisteredWorkflow, bool]:
        """Store a new version. Returns (stored, created); identical content is a no-op."""
        key = (workflow.name, workflow.version)
        with self._lock:
            existing = self._workflows.get(key)
            if existing is None:
                self._workflows[key] = workflow
                return workflow, True
        if existing.digest != workflow.digest:
            raise VersionConflictError.for_version(workflow.name, workflow.version)
        return existing, False

    def get_workflow(self, name: str, version: int) -> RegisteredWorkflow | None:
        return self._workflows.get((name, version))

    def latest_workflow(self, name: str) -> RegisteredWorkflow | None:
        return next((w for w in reversed(self.list_workflows()) if w.name == name), None)

    def list_workflows(self) -> list[RegisteredWorkflow]:
        with self._lock:
            workflows = list(self._workflows.values())
        return sorted(workflows, key=lambda w: (w.name, w.version))

    def create_run(self, run: RunRecord) -> None:
        with self._lock:
            if run.run_id in self._runs:
                raise RunExistsError(run.run_id)
            self._runs[run.run_id] = run

    def put_run(self, run: RunRecord) -> None:
        """Overwrite a run record (used by the local executor to save the finished run)."""
        with self._lock:
            self._runs[run.run_id] = run

    def get_run(self, run_id: str, consistent: bool = False) -> RunRecord | None:
        return self._runs.get(run_id)

    def list_runs(self, workflow: str | None = None, limit: int = 50) -> list[RunRecord]:
        with self._lock:
            runs = [r for r in self._runs.values() if workflow in (None, r.workflow_name)]
        return sorted(runs, key=lambda r: r.submitted_at, reverse=True)[:limit]
