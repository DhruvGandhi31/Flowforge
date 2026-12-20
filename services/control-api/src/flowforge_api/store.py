"""In-memory registry and run store for Milestone 1 (DynamoDB replaces it in Milestone 2).

``put_workflow`` is a conditional write, the in-memory equivalent of DynamoDB's
``attribute_not_exists``: a registered version is never overwritten.
"""

import threading

from flowforge_api.models import RegisteredWorkflow
from flowforge_schema import RunRecord


class VersionConflictError(Exception):
    pass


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
            raise VersionConflictError(
                f"workflow '{workflow.name}' version {workflow.version} is already registered "
                "with different content; register a new version instead"
            )
        return existing, False

    def get_workflow(self, name: str, version: int) -> RegisteredWorkflow | None:
        return self._workflows.get((name, version))

    def list_workflows(self) -> list[RegisteredWorkflow]:
        with self._lock:
            workflows = list(self._workflows.values())
        return sorted(workflows, key=lambda w: (w.name, w.version))

    def put_run(self, run: RunRecord) -> None:
        with self._lock:
            self._runs[run.run_id] = run

    def get_run(self, run_id: str) -> RunRecord | None:
        return self._runs.get(run_id)

    def list_runs(self, workflow: str | None = None, limit: int = 50) -> list[RunRecord]:
        with self._lock:
            runs = [r for r in self._runs.values() if workflow in (None, r.workflow_name)]
        return sorted(runs, key=lambda r: r.submitted_at, reverse=True)[:limit]
