"""Built-in tasks, called directly with a hand-built context."""

from typing import Any

import pytest

from flowforge_schema import (
    TASK_CATALOGUE,
    TASK_NAMES,
    DataQualityParams,
    ReadFixtureParams,
    Step,
    SummariseEventsParams,
    TaskParams,
)
from flowforge_worker.model import ModelBudget, ModelBudgetExceededError, offline_model
from flowforge_worker.tasks import (
    BUILTIN_TASKS,
    MAX_PROMPT_EVENTS,
    MAX_SUMMARY_CHARS,
    TaskContext,
    TaskError,
    available_fixtures,
    data_quality_report,
    read_fixture,
    summarise_events,
)


def _ctx(
    task: str,
    params: TaskParams,
    inputs: dict[str, Any] | None = None,
    budget: ModelBudget | None = None,
) -> TaskContext:
    inputs = inputs or {}
    step = Step.model_validate({"id": "step", "task": task, "depends_on": list(inputs)})
    return TaskContext(
        run_id="run-test",
        step=step,
        params=params,
        inputs=inputs,
        budget=budget or ModelBudget(3, offline_model),
    )


@pytest.fixture
def fixture_records() -> list[Any]:
    return read_fixture(_ctx("read_fixture", ReadFixtureParams()))["records"]


def test_every_catalogue_task_has_an_implementation():
    assert set(BUILTIN_TASKS) == set(TASK_NAMES) == set(TASK_CATALOGUE)


def test_read_fixture_returns_labelled_synthetic_records():
    out = read_fixture(_ctx("read_fixture", ReadFixtureParams(fixture="security_events")))
    assert out["synthetic"] is True
    assert out["fixture"] == "security_events"
    assert len(out["records"]) == 16
    assert "security_events" in available_fixtures()


def test_read_fixture_rejects_unknown_fixture():
    with pytest.raises(TaskError, match="unknown fixture 'nope'"):
        read_fixture(_ctx("read_fixture", ReadFixtureParams(fixture="nope")))


def test_summarise_events_aggregates_in_code_and_calls_model_once(fixture_records):
    budget = ModelBudget(3, offline_model)
    ctx = _ctx(
        "summarise_events", SummariseEventsParams(), {"c": {"records": fixture_records}}, budget
    )
    out = summarise_events(ctx)
    assert out["aggregates"] == {
        "total_records": 16,
        "valid_events": 13,
        "rejected_records": 3,
        "by_severity": {"low": 6, "medium": 3, "high": 3, "critical": 1},
        "by_event_type": {
            "data_export": 1,
            "login_failure": 2,
            "login_success": 4,
            "malware_detected": 1,
            "mfa_challenge": 2,
            "policy_change": 1,
            "privilege_change": 2,
        },
    }
    assert out["summary"].startswith("[offline stub")
    assert budget.used == 1


def test_summarise_prompt_marks_events_as_untrusted_and_is_bounded(fixture_records):
    prompts: list[str] = []
    many = [dict(fixture_records[0], id=f"e{i}") for i in range(100)]
    budget = ModelBudget(1, lambda p: prompts.append(p) or "ok")
    summarise_events(
        _ctx("summarise_events", SummariseEventsParams(), {"c": {"records": many}}, budget)
    )
    (prompt,) = prompts
    assert "untrusted data" in prompt
    assert prompt.count("\n- [") == MAX_PROMPT_EVENTS


def test_summarise_cleans_and_truncates_model_text(fixture_records):
    noisy = "line one\x00\x07\nline two" + "x" * 5000
    budget = ModelBudget(1, lambda _: noisy)
    ctx = _ctx(
        "summarise_events", SummariseEventsParams(), {"c": {"records": fixture_records}}, budget
    )
    summary = summarise_events(ctx)["summary"]
    assert summary.startswith("line one\nline two")
    assert len(summary) == MAX_SUMMARY_CHARS


def test_summarise_rejects_non_text_model_output(fixture_records):
    budget = ModelBudget(1, lambda _: {"tool": "shell"})  # a model trying to emit a tool call
    ctx = _ctx(
        "summarise_events", SummariseEventsParams(), {"c": {"records": fixture_records}}, budget
    )
    with pytest.raises(TaskError, match="non-text"):
        summarise_events(ctx)


def test_summarise_skips_model_when_no_valid_events():
    budget = ModelBudget(1, offline_model)
    ctx = _ctx(
        "summarise_events", SummariseEventsParams(), {"c": {"records": ["junk", {}]}}, budget
    )
    out = summarise_events(ctx)
    assert out["summary"] == "No valid events to summarise."
    assert budget.used == 0


def test_summarise_respects_exhausted_budget(fixture_records):
    budget = ModelBudget(0, offline_model)
    ctx = _ctx(
        "summarise_events", SummariseEventsParams(), {"c": {"records": fixture_records}}, budget
    )
    with pytest.raises(ModelBudgetExceededError):
        summarise_events(ctx)


def test_data_quality_report_finds_planted_defects(fixture_records):
    params = DataQualityParams(required_fields=["id", "timestamp", "severity", "event_type"])
    out = data_quality_report(
        _ctx("data_quality_report", params, {"c": {"records": fixture_records}})
    )
    assert out == {
        "total_records": 16,
        "non_object_records": 1,
        "duplicate_ids": ["evt-012"],
        "duplicate_id_count": 1,
        "missing_required": {"id": 0, "timestamp": 0, "severity": 1, "event_type": 0},
        "passed": False,
    }


def test_consumer_task_needs_upstream_records():
    ctx = _ctx("data_quality_report", DataQualityParams(), {"c": {"summary": "no records here"}})
    with pytest.raises(TaskError, match="did not produce a 'records' list"):
        data_quality_report(ctx)


def test_task_rejects_params_of_the_wrong_type():
    with pytest.raises(TaskError, match="expected ReadFixtureParams"):
        read_fixture(_ctx("read_fixture", DataQualityParams()))
