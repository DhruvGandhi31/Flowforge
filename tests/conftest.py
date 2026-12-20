from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / "workflows"


@pytest.fixture
def workflows_dir() -> Path:
    return WORKFLOWS_DIR


@pytest.fixture
def example_yaml() -> str:
    return (WORKFLOWS_DIR / "security-event-summary.yaml").read_text(encoding="utf-8")


@pytest.fixture
def base_spec() -> dict[str, Any]:
    """The spec's example workflow as a fresh, mutable dict."""
    return {
        "name": "security-event-summary",
        "version": 1,
        "trigger": "manual",
        "policy": {
            "allowed_tasks": ["read_fixture", "summarise_events"],
            "max_model_calls": 3,
            "max_runtime_seconds": 180,
        },
        "steps": [
            {"id": "collect", "task": "read_fixture"},
            {"id": "summarise", "task": "summarise_events", "depends_on": ["collect"]},
        ],
    }


@pytest.fixture
def to_yaml() -> Callable[[dict[str, Any]], str]:
    return lambda data: yaml.safe_dump(data, sort_keys=False)
