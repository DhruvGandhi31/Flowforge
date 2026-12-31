"""DynamoStore conditional writes and queries, against moto."""

from datetime import UTC, datetime, timedelta

import pytest

from jobpermit_schema import RunStatus, StepResult, StepStatus
from jobpermit_worker.model import ModelBudgetExceededError
from jobpermit_worker.runner import finalize_record, new_pending_run, new_run_id
from jobpermit_worker.store import (
    DynamoBudget,
    RunExistsError,
    StepStateError,
    VersionConflictError,
)


@pytest.fixture
def workflow(store, make_registered, example_yaml):
    registered = make_registered(example_yaml)
    store.put_workflow(registered)
    return registered


@pytest.fixture
def pending(store, workflow):
    run = new_pending_run(workflow.spec, new_run_id(), "manual")
    store.create_run(run)
    return run


def test_workflow_versions_are_insert_only(store, make_registered, example_yaml):
    first = make_registered(example_yaml)
    assert store.put_workflow(first) == (first, True)

    again = make_registered("# reformatted\n" + example_yaml)
    stored, created = store.put_workflow(again)
    assert created is False
    assert stored.spec_yaml == example_yaml  # the original is kept

    changed = make_registered(example_yaml.replace("max_model_calls: 3", "max_model_calls: 4"))
    with pytest.raises(VersionConflictError, match="already registered with different content"):
        store.put_workflow(changed)


def test_workflow_round_trip_revalidates_spec(store, workflow):
    loaded = store.get_workflow(workflow.name, workflow.version, consistent=True)
    assert loaded is not None
    assert loaded.spec == workflow.spec
    assert loaded.digest == workflow.spec.digest()
    assert store.get_workflow(workflow.name, 99) is None
    assert [(w.name, w.version) for w in store.list_workflows()] == [(workflow.name, 1)]


def test_run_is_created_once_and_round_trips(store, pending):
    with pytest.raises(RunExistsError):
        store.create_run(pending)
    loaded = store.get_run(pending.run_id, consistent=True)
    assert loaded == pending
    assert loaded.status is RunStatus.PENDING
    assert loaded.deadline_at == pending.submitted_at + timedelta(seconds=180)


def test_list_runs_newest_first_by_workflow_and_overall(
    store, workflow, make_registered, workflows_dir
):
    other = make_registered((workflows_dir / "event-data-quality.yaml").read_text(encoding="utf-8"))
    store.put_workflow(other)
    base = datetime(2026, 12, 1, tzinfo=UTC)
    ids = []
    for i, wf in enumerate([workflow, workflow, other]):
        run = new_pending_run(wf.spec, new_run_id(), "manual", now=base + timedelta(seconds=i))
        store.create_run(run)
        ids.append(run.run_id)

    assert [r.run_id for r in store.list_runs()] == ids[::-1]
    assert [r.run_id for r in store.list_runs(workflow=workflow.name)] == [ids[1], ids[0]]
    assert len(store.list_runs(limit=1)) == 1


def test_step_moves_pending_running_terminal_only(store, pending):
    now = datetime.now(UTC)
    with pytest.raises(StepStateError):  # cannot finish a step that never started
        store.finish_step(pending.run_id, 0, pending.steps[0])

    store.claim_step(pending.run_id, 0, now)
    run = store.get_run(pending.run_id, consistent=True)
    assert run.status is RunStatus.RUNNING
    assert run.steps[0].status is StepStatus.RUNNING
    with pytest.raises(StepStateError):  # a duplicate delivery cannot claim it again
        store.claim_step(pending.run_id, 0, now)

    done = StepResult(
        step_id="collect", task="read_fixture", status=StepStatus.SUCCEEDED, attempts=1
    )
    store.finish_step(pending.run_id, 0, done)
    with pytest.raises(StepStateError):
        store.finish_step(pending.run_id, 0, done)
    assert store.get_run(pending.run_id, consistent=True).steps[0].status is StepStatus.SUCCEEDED


def test_model_budget_counter_never_passes_the_limit(store, pending):
    budget = DynamoBudget(store, pending.run_id, limit=2, client=lambda prompt: "ok")
    assert budget.call("a") == "ok"
    assert budget.call("b") == "ok"
    with pytest.raises(ModelBudgetExceededError):
        budget.call("c")
    assert store.get_run(pending.run_id, consistent=True).model_calls == 2


def test_finished_run_is_never_reopened(store, pending):
    final = finalize_record(pending, "StartExecutionFailed")
    assert store.save_final(final) is True
    assert store.save_final(final) is False
    with pytest.raises(StepStateError):
        store.claim_step(pending.run_id, 0, datetime.now(UTC))
    stored = store.get_run(pending.run_id, consistent=True)
    assert stored.status is RunStatus.FAILED
    assert [s.status for s in stored.steps] == [StepStatus.SKIPPED, StepStatus.SKIPPED]
