"""Local runner: happy paths, failure handling, policy limits, CLI."""

import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from jobpermit_schema import (
    TERMINAL_RUN_STATUSES,
    RunError,
    RunStatus,
    StepStatus,
    parse_spec,
)
from jobpermit_worker.__main__ import main as run_cli
from jobpermit_worker.runner import (
    MAX_OUTPUT_BYTES,
    finalize_record,
    new_pending_run,
    run_workflow,
)
from jobpermit_worker.tasks import BUILTIN_TASKS, TaskError


def _with(task_name, fn):
    return {**BUILTIN_TASKS, task_name: fn}


def test_example_workflow_succeeds(example_yaml):
    spec = parse_spec(example_yaml)
    record = run_workflow(spec)
    assert record.status is RunStatus.SUCCEEDED
    assert uuid.UUID(record.run_id)
    assert record.workflow_name == "security-event-summary"
    assert record.workflow_version == 1
    assert record.spec_digest == spec.digest()
    assert record.trigger_type == "manual"
    assert record.model_calls == 1
    assert record.error is None
    assert [(s.step_id, s.status) for s in record.steps] == [
        ("collect", StepStatus.SUCCEEDED),
        ("summarise", StepStatus.SUCCEEDED),
    ]
    assert record.steps[1].output["aggregates"]["valid_events"] == 13
    assert record.started_at <= record.finished_at


def test_data_quality_workflow_makes_no_model_calls(workflows_dir):
    spec = parse_spec((workflows_dir / "event-data-quality.yaml").read_text(encoding="utf-8"))
    record = run_workflow(spec)
    assert record.status is RunStatus.SUCCEEDED
    assert record.model_calls == 0
    assert record.steps[1].output["duplicate_ids"] == ["evt-012"]


def test_task_crash_fails_run_skips_rest_and_hides_exception_text(example_yaml):
    def crash(ctx):
        raise RuntimeError("secret-value-123 leaked in an exception message")

    record = run_workflow(parse_spec(example_yaml), tasks=_with("read_fixture", crash))
    assert record.status is RunStatus.FAILED
    assert [s.status for s in record.steps] == [StepStatus.FAILED, StepStatus.SKIPPED]
    assert record.error is not None
    assert record.error.model_dump() == {
        "type": "RuntimeError",
        "message": "unhandled error in task",
        "step_id": "collect",
    }
    assert "secret-value-123" not in record.model_dump_json()


def test_expected_task_error_message_is_kept(example_yaml):
    def refuse(ctx):
        raise TaskError("fixture is empty")

    record = run_workflow(parse_spec(example_yaml), tasks=_with("read_fixture", refuse))
    assert record.status is RunStatus.FAILED
    assert record.error is not None
    assert (record.error.type, record.error.message) == ("TaskError", "fixture is empty")


def test_hung_task_times_out_at_max_runtime(base_spec, to_yaml):
    base_spec["policy"]["max_runtime_seconds"] = 1

    def hang(ctx):
        time.sleep(5)
        return {"records": []}

    start = time.monotonic()
    record = run_workflow(parse_spec(to_yaml(base_spec)), tasks=_with("read_fixture", hang))
    elapsed = time.monotonic() - start
    assert record.status is RunStatus.TIMED_OUT
    assert [s.status for s in record.steps] == [StepStatus.TIMED_OUT, StepStatus.SKIPPED]
    assert record.error is not None
    assert record.error.type == "StepTimeoutError"
    assert elapsed < 3


def test_model_budget_is_per_run_and_enforced(base_spec, to_yaml):
    base_spec["policy"]["max_model_calls"] = 1

    def greedy(ctx):
        ctx.budget.call("first")
        ctx.budget.call("second")
        return {}

    record = run_workflow(parse_spec(to_yaml(base_spec)), tasks=_with("summarise_events", greedy))
    assert record.status is RunStatus.FAILED
    assert record.error is not None
    assert record.error.type == "ModelBudgetExceededError"
    assert record.model_calls == 1


@pytest.mark.parametrize(
    ("output", "message"),
    [
        (["not", "an", "object"], "must be a JSON object"),
        ({"when": object()}, "not JSON-serialisable"),
        ({"blob": "x" * MAX_OUTPUT_BYTES}, "exceeds"),
    ],
)
def test_step_output_must_be_bounded_json(example_yaml, output, message):
    record = run_workflow(parse_spec(example_yaml), tasks=_with("read_fixture", lambda _: output))
    assert record.status is RunStatus.FAILED
    assert record.error is not None
    assert record.error.type == "TaskError"
    assert message in record.error.message


def test_runs_always_reach_a_terminal_state(example_yaml):
    spec = parse_spec(example_yaml)
    outcomes = [
        run_workflow(spec),
        run_workflow(spec, tasks=_with("read_fixture", lambda _: 1 / 0)),
    ]
    assert all(r.status in TERMINAL_RUN_STATUSES for r in outcomes)
    assert all(
        s.status not in (StepStatus.PENDING, StepStatus.RUNNING) for r in outcomes for s in r.steps
    )


def test_run_cli(workflows_dir, tmp_path, capsys):
    assert run_cli([str(workflows_dir / "security-event-summary.yaml")]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: bad\n", encoding="utf-8")
    assert run_cli([str(bad)]) == 2


# --- run records for the deployed path ----------------------------------------------------------


def test_pending_run_lists_steps_in_execution_order_with_a_deadline(example_yaml):
    spec = parse_spec(example_yaml)
    now = datetime(2026, 12, 1, tzinfo=UTC)
    run = new_pending_run(spec, "run-1", "manual", now=now)
    assert run.status is RunStatus.PENDING
    assert run.deadline_at == now + timedelta(seconds=180)
    assert [(s.step_id, s.status) for s in run.steps] == [
        ("collect", StepStatus.PENDING),
        ("summarise", StepStatus.PENDING),
    ]
    assert run.spec_digest == spec.digest()


def _with_steps(example_yaml, *statuses, error=None):
    run = new_pending_run(parse_spec(example_yaml), "run-1", "manual")
    steps = [
        s.model_copy(
            update={"status": status, "error": error if status in ("failed", "timed_out") else None}
        )
        for s, status in zip(run.steps, statuses, strict=True)
    ]
    return run.model_copy(update={"steps": steps, "status": RunStatus.RUNNING})


@pytest.mark.parametrize(
    ("statuses", "failure", "run_status", "step_statuses", "error_type"),
    [
        (("succeeded", "succeeded"), None, "succeeded", ["succeeded", "succeeded"], None),
        (("failed", "pending"), "StepFailed", "failed", ["failed", "skipped"], "TaskError"),
        (
            ("timed_out", "pending"),
            "StepTimedOut",
            "timed_out",
            ["timed_out", "skipped"],
            "TaskError",
        ),
        (
            ("running", "pending"),
            "Lambda.Unknown",
            "failed",
            ["failed", "skipped"],
            "Lambda.Unknown",
        ),
        (
            ("pending", "pending"),
            "States.Timeout",
            "failed",
            ["skipped", "skipped"],
            "States.Timeout",
        ),
        (("succeeded", "pending"), None, "failed", ["succeeded", "skipped"], "RunFailed"),
    ],
)
def test_finalize_record_derives_terminal_state(
    example_yaml, statuses, failure, run_status, step_statuses, error_type
):
    error = RunError(type="TaskError", message="boom", step_id="collect")
    final = finalize_record(_with_steps(example_yaml, *statuses, error=error), failure)
    assert final.status == run_status
    assert final.status in TERMINAL_RUN_STATUSES
    assert [s.status for s in final.steps] == step_statuses
    assert (final.error.type if final.error else None) == error_type
    assert final.finished_at is not None


def test_side_effecting_step_needs_explicit_approval_locally(workflows_dir, capsys):
    path = str(workflows_dir / "approved-quality-report.yaml")
    assert run_cli([path]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["error"]["type"] == "ApprovalRequiredError"
    assert run_cli([path, "--approve"]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["steps"][-1]["output"]["published_to"].startswith("offline://")
