"""Model access for tasks, metered by the workflow's ``max_model_calls`` policy.

Tasks never hold a model client directly: they call ``Budget.call``, which refuses once the run's
budget is spent. ``ModelBudget`` counts in memory (local runner); the deployed worker counts with a
conditional DynamoDB update (``flowforge_worker.store.DynamoBudget``) because a run's steps execute
in separate Lambda invocations. Only an offline stand-in model exists until Milestone 4.
"""

import threading
from collections.abc import Callable
from typing import Protocol

ModelClient = Callable[[str], str]


class ModelBudgetExceededError(Exception):
    pass


class Budget(Protocol):
    def call(self, prompt: str) -> str: ...


def offline_model(prompt: str) -> str:
    """Deterministic stand-in for local runs and tests. Makes no network call."""
    return f"[offline stub: no language model was called; prompt was {len(prompt)} chars]"


class ModelBudget:
    """Per-run model-call counter shared by every step of the run."""

    def __init__(self, limit: int, client: ModelClient) -> None:
        self.limit = limit
        self._client = client
        self._used = 0
        self._lock = threading.Lock()

    @property
    def used(self) -> int:
        return self._used

    def call(self, prompt: str) -> str:
        with self._lock:
            if self._used >= self.limit:
                raise ModelBudgetExceededError(f"max_model_calls ({self.limit}) reached")
            self._used += 1
        return self._client(prompt)
