"""Worker Lambda against moto: step execution, persistence, duplicates, finalize."""

import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import boto3
import pytest
from pydantic import ValidationError

from flowforge_schema import RunStatus, StepStatus
from flowforge_worker import handler as worker
from flowforge_worker.runner import new_pending_run, new_run_id
from flowforge_worker.store import ArtefactStore
from flowforge_worker.tasks import BUILTIN_TASKS


@pytest.fixture
def submit(store, make_registered, example_yaml):
    """Register a spec (default: the example) and create a pending run for it."""

    def create(spec_yaml: str = example_yaml, now: datetime | None = None):
        registered = make_registered(spec_yaml)
        store.put_workflow(registered)
        run = new_pending_run(registered.spec, new_run_id(), "manual", now=now)
        store.create_run(run)
        return run

    return create


def _counting(task_name, fn=None):
    calls = []

    def wrapped(ctx):
        calls.append(ctx.step.id)
        return (fn or BUILTIN_TASKS[task_name])(ctx)

    return {**BUILTIN_TASKS, task_name: wrapped}, calls


def test_happy_path_persists_artefacts_and_succeeds(submit, drive, settings):
    run = submit()
    final = drive(run.run_id)

    assert final.status is RunStatus.SUCCEEDED
    assert final.error is None
    assert final.model_calls == 1
    assert final.started_at is not None
    assert final.finished_at is not None
    assert [(s.step_id, s.status) for s in final.steps] == [
        ("collect", StepStatus.SUCCEEDED),
        ("summarise", StepStatus.SUCCEEDED),
    ]
    assert all(s.output is None for s in final.steps)  # outputs live in S3, not in the record
    key = final.steps[1].artefact_key
    assert key == ArtefactStore.key(run.run_id, "summarise")
    body = boto3.client("s3").get_object(Bucket=settings.artefacts_bucket, Key=key)["Body"].read()
    assert json.loads(body)["aggregates"]["valid_events"] == 13


def test_lambda_entry_point_validates_events(submit, settings):
    worker._resources.cache_clear()
    run = submit()
    context = SimpleNamespace(get_remaining_time_in_millis=lambda: 60_000)
    out = worker.handler(
        {"action": "run_step", "run_id": run.run_id, "step_id": "collect"}, context
    )
    assert out == {"step_id": "collect", "status": "succeeded"}
    with pytest.raises(ValidationError):
        worker.handler({"action": "run_step", "run_id": run.run_id}, context)
    with pytest.raises(ValidationError):
        worker.handler({"action": "drop_table", "run_id": run.run_id}, context)
    worker._resources.cache_clear()


def test_task_crash_fails_run_and_skips_the_rest(submit, drive):
    def crash(ctx):
        raise RuntimeError("secret-value-123")

    run = submit()
    final = drive(run.run_id, tasks={**BUILTIN_TASKS, "read_fixture": crash})
    assert final.status is RunStatus.FAILED
    assert [s.status for s in final.steps] == [StepStatus.FAILED, StepStatus.SKIPPED]
    assert final.error.model_dump() == {
        "type": "RuntimeError",
        "message": "unhandled error in task",
        "step_id": "collect",
    }
    assert "secret-value-123" not in final.model_dump_json()


def test_duplicate_delivery_of_a_finished_step_does_not_rerun(submit, store, artefacts):
    tasks, calls = _counting("read_fixture")
    run = submit()
    first = worker.run_step(run.run_id, "collect", store, artefacts, 60.0, tasks=tasks)
    again = worker.run_step(run.run_id, "collect", store, artefacts, 60.0, tasks=tasks)
    assert first == {"step_id": "collect", "status": "succeeded"}
    assert again == {"step_id": "collect", "status": "succeeded", "duplicate": True}
    assert calls == ["collect"]


def test_duplicate_delivery_while_running_is_refused(submit, store, artefacts):
    run = submit()
    store.claim_step(run.run_id, 0, datetime.now(UTC))  # another invocation holds the step
    with pytest.raises(worker.DuplicateDeliveryError):
        worker.run_step(run.run_id, "collect", store, artefacts, 60.0)


def test_model_budget_is_shared_across_invocations(submit, drive):
    two_summaries = """
name: double-summary
version: 1
trigger: manual
policy:
  allowed_tasks: [read_fixture, summarise_events]
  max_model_calls: 1
  max_runtime_seconds: 60
steps:
  - {id: collect, task: read_fixture}
  - {id: first, task: summarise_events, depends_on: [collect]}
  - {id: second, task: summarise_events, depends_on: [collect]}
"""
    run = submit(two_summaries)
    final = drive(run.run_id)
    assert final.status is RunStatus.FAILED
    assert final.model_calls == 1
    assert final.error.type == "ModelBudgetExceededError"
    assert final.error.step_id == "second"


def test_registry_tampering_is_detected_by_digest(submit, store, settings, drive):
    run = submit()
    table = boto3.resource("dynamodb").Table(settings.workflows_table)
    item = table.get_item(Key={"name": run.workflow_name, "version": 1})["Item"]
    spec = json.loads(item["spec_json"])
    spec["policy"]["max_model_calls"] = 50
    table.put_item(Item={**item, "spec_json": json.dumps(spec)})

    final = drive(run.run_id)
    assert final.status is RunStatus.FAILED
    assert final.error.type == "SpecDigestMismatch"
    assert final.model_calls == 0


def test_past_deadline_times_out_without_running(submit, drive):
    tasks, calls = _counting("read_fixture")
    run = submit(now=datetime.now(UTC) - timedelta(hours=1))
    final = drive(run.run_id, tasks=tasks)
    assert final.status is RunStatus.TIMED_OUT
    assert final.steps[0].status is StepStatus.TIMED_OUT
    assert final.error.type == "StepTimeoutError"
    assert calls == []


def test_hung_task_is_cut_at_the_lambda_budget(submit, store, artefacts):
    def hang(ctx):
        time.sleep(5)
        return {"records": []}

    run = submit()
    tasks = {**BUILTIN_TASKS, "read_fixture": hang}
    out = worker.run_step(run.run_id, "collect", store, artefacts, 1.0, tasks=tasks)
    assert out == {"step_id": "collect", "status": "timed_out"}


def test_finalize_marks_a_step_that_never_reported_as_failed(submit, store):
    run = submit()
    store.claim_step(run.run_id, 0, datetime.now(UTC))  # worker crashed after claiming
    out = worker.finalize(run.run_id, {"Error": "Lambda.Unknown", "Cause": "raw text"}, store)
    assert out == {"run_id": run.run_id, "status": "failed"}
    final = store.get_run(run.run_id, consistent=True)
    assert [s.status for s in final.steps] == [StepStatus.FAILED, StepStatus.SKIPPED]
    assert final.error.type == "Lambda.Unknown"
    assert "raw text" not in final.model_dump_json()  # the Cause is never stored


def test_finalize_is_idempotent(submit, store, drive):
    run = submit()
    first = drive(run.run_id)
    again = worker.finalize(run.run_id, None, store)
    assert again == {"run_id": run.run_id, "status": "succeeded"}
    assert store.get_run(run.run_id, consistent=True).finished_at == first.finished_at
