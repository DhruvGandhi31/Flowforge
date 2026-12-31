"""Failure injection against moto: retries, fencing, reconciliation, terminal states."""

from datetime import UTC, datetime

import pytest

from jobpermit_schema import TERMINAL_RUN_STATUSES, RunStatus, StepStatus
from jobpermit_worker import handler as worker
from jobpermit_worker.runner import new_pending_run, new_run_id
from jobpermit_worker.store import StepStateError
from jobpermit_worker.tasks import BUILTIN_TASKS, TaskError, TransientTaskError

from .conftest import WorkerCrash


@pytest.fixture
def submit(store, make_registered, example_yaml):
    def create(spec_yaml: str = example_yaml):
        registered = make_registered(spec_yaml)
        store.put_workflow(registered)
        run = new_pending_run(registered.spec, new_run_id(), "manual")
        store.create_run(run)
        return run

    return create


def _failing(times, error):
    """read_fixture that raises ``error`` for its first ``times`` calls."""
    calls = []

    def task(ctx):
        calls.append(ctx.step.id)
        if len(calls) <= times:
            raise error
        return BUILTIN_TASKS["read_fixture"](ctx)

    return {**BUILTIN_TASKS, "read_fixture": task}, calls


@pytest.mark.parametrize("error", [TransientTaskError("throttled"), WorkerCrash()])
def test_transient_failure_is_retried_and_the_run_succeeds(submit, drive, error):
    tasks, calls = _failing(2, error)
    final = drive(submit().run_id, tasks=tasks)
    assert final.status is RunStatus.SUCCEEDED
    assert len(calls) == 3
    assert [s.attempts for s in final.steps] == [3, 1]


def test_retries_stop_at_the_limit_and_keep_the_reason(submit, drive):
    tasks, calls = _failing(99, TransientTaskError("throttled"))
    final = drive(submit().run_id, tasks=tasks)
    assert final.status is RunStatus.FAILED
    assert len(calls) == worker.MAX_RETRIES + 1
    assert (final.error.type, final.error.message) == ("TransientTaskError", "throttled")
    assert final.steps[1].status is StepStatus.SKIPPED


def test_worker_that_always_crashes_ends_as_a_failed_run(submit, drive):
    tasks, calls = _failing(99, WorkerCrash())
    final = drive(submit().run_id, tasks=tasks)
    assert final.status is RunStatus.FAILED
    assert len(calls) == worker.MAX_RETRIES + 1
    assert final.error.type == "Lambda.Unknown"


def test_permanent_failure_is_not_retried(submit, drive):
    tasks, calls = _failing(99, TaskError("bad input"))
    final = drive(submit().run_id, tasks=tasks)
    assert final.status is RunStatus.FAILED
    assert len(calls) == 1


def test_unreadable_upstream_artefact_is_retried_then_reported(submit, store, artefacts):
    run = submit()
    worker.run_step(run.run_id, "collect", store, artefacts, 60.0)
    artefacts._bucket = "no-such-bucket"
    for retry in range(worker.MAX_RETRIES):
        with pytest.raises(TransientTaskError):
            worker.run_step(run.run_id, "summarise", store, artefacts, 60.0, retry_count=retry)
    out = worker.run_step(
        run.run_id, "summarise", store, artefacts, 60.0, retry_count=worker.MAX_RETRIES
    )
    assert out["status"] == "failed"
    step = store.get_run(run.run_id, consistent=True).steps[1]
    assert step.error.type == "ArtefactReadError"


def test_superseded_attempt_cannot_record_a_result(submit, store):
    run = submit()
    now = datetime.now(UTC)
    store.claim_step(run.run_id, 0, now, attempt=1)
    store.claim_step(run.run_id, 0, now, attempt=2)  # the retry takes over
    stale = run.steps[0].model_copy(update={"status": StepStatus.SUCCEEDED, "attempts": 1})
    with pytest.raises(StepStateError):
        store.finish_step(run.run_id, 0, stale)
    with pytest.raises(StepStateError):
        store.claim_step(run.run_id, 0, now, attempt=1)


def test_aborted_execution_is_reconciled(submit, store):
    run = submit()
    store.claim_step(run.run_id, 0, datetime.now(UTC))
    out = worker.finalize(run.run_id, {"Error": "ABORTED"}, store)  # sent by the EventBridge rule
    assert out["status"] == "failed"
    final = store.get_run(run.run_id, consistent=True)
    assert final.error.type == "ABORTED"
    again = worker.finalize(run.run_id, {"Error": "ABORTED"}, store)
    assert again == out
    assert store.get_run(run.run_id, consistent=True) == final


def test_50_mock_runs_with_injected_failures_all_reach_a_terminal_state(submit, drive, store):
    def scenario(i):
        return [
            (BUILTIN_TASKS, "succeeded"),
            (_failing(1, TransientTaskError("throttled"))[0], "succeeded"),
            (_failing(1, WorkerCrash())[0], "succeeded"),
            (_failing(99, WorkerCrash())[0], "failed"),
            (_failing(99, TaskError("bad input"))[0], "failed"),
        ][i % 5]

    expected = {}
    for i in range(50):
        tasks, status = scenario(i)
        run = submit()
        expected[run.run_id] = status
        drive(run.run_id, tasks=tasks)
    stored = {r.run_id: r for r in store.list_runs(limit=50)}
    assert {run_id: r.status for run_id, r in stored.items()} == expected
    assert all(r.status in TERMINAL_RUN_STATUSES for r in stored.values())
    assert all(s.status not in ("pending", "running") for r in stored.values() for s in r.steps)
