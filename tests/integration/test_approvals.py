"""Approval gate: who may decide, what a decision does, and that nothing runs without one."""

import json
from datetime import timedelta
from types import SimpleNamespace

import boto3
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from flowforge_api.app import create_app, get_caller
from flowforge_api.executor import StepFunctionsExecutor
from flowforge_schema import RunStatus, StepStatus
from flowforge_worker import handler as worker
from flowforge_worker.runner import new_pending_run, new_run_id

from .conftest import APPROVER

OPERATOR = "arn:aws:iam::123456789012:user/operator"


class FakeStepFunctions:
    """Records callbacks. ``fail_with`` makes the next callback raise that error code."""

    def __init__(self):
        self.calls = []
        self.fail_with = None

    def _callback(self, name, kwargs):
        if self.fail_with:
            code, self.fail_with = self.fail_with, None
            raise ClientError({"Error": {"Code": code}}, name)
        self.calls.append((name, kwargs))

    def send_task_success(self, **kwargs):
        self._callback("success", kwargs)

    def send_task_failure(self, **kwargs):
        self._callback("failure", kwargs)


@pytest.fixture
def sfn():
    return FakeStepFunctions()


@pytest.fixture
def api(store, sfn):
    app = create_app(store, StepFunctionsExecutor(sfn, "arn", store), approvers=[APPROVER])
    identity = SimpleNamespace(arn=APPROVER)
    app.dependency_overrides[get_caller] = lambda: identity.arn
    client = TestClient(app)

    def decide(run_id, step_id="publish", decision="approve", caller=APPROVER):
        identity.arn = caller
        path = f"/runs/{run_id}/steps/{step_id}/approval"
        return client.post(path, json={"decision": decision})

    return decide


@pytest.fixture
def run(store, make_registered, workflows_dir):
    text = (workflows_dir / "approved-quality-report.yaml").read_text(encoding="utf-8")
    registered = make_registered(text)
    store.put_workflow(registered)
    pending = new_pending_run(registered.spec, new_run_id(), "manual", submitted_by=OPERATOR)
    store.create_run(pending)
    return pending


@pytest.fixture
def waiting(run, store, artefacts):
    for step_id in ("collect", "quality"):
        worker.run_step(run.run_id, step_id, store, artefacts, 60.0)
    worker.request_approval(run.run_id, "publish", "secret-token", store)
    return run


def _published(settings):
    listing = boto3.client("s3").list_objects_v2(
        Bucket=settings.artefacts_bucket, Prefix="published/"
    )
    return [o["Key"] for o in listing.get("Contents", [])]


def test_approved_step_publishes_and_the_run_succeeds(run, drive, api, sfn, settings):
    final = drive(run.run_id, decide=lambda run_id, step_id: api(run_id, step_id))
    assert final.status is RunStatus.SUCCEEDED
    approval = final.steps[2].approval
    assert (approval.decision, approval.decided_by) == ("approve", APPROVER)
    assert final.submitted_by == OPERATOR
    assert _published(settings) == [f"published/{run.run_id}/publish.json"]
    assert [name for name, _ in sfn.calls] == ["success"]


def test_rejected_step_never_runs(waiting, api, sfn, store, settings):
    response = api(waiting.run_id, decision="reject")
    assert response.status_code == 200
    assert response.json()["steps"][2]["status"] == "failed"
    assert sfn.calls == [("failure", {"taskToken": "secret-token", "error": "ApprovalRejected"})]
    worker.finalize(waiting.run_id, {"Error": "ApprovalRejected"}, store)
    final = store.get_run(waiting.run_id, consistent=True)
    assert final.status is RunStatus.FAILED
    assert final.error.type == "ApprovalRejected"
    assert _published(settings) == []


def test_unanswered_approval_times_out(run, drive, settings):
    final = drive(run.run_id)
    assert final.status is RunStatus.FAILED
    assert final.error.type == "ApprovalTimedOut"
    assert _published(settings) == []


@pytest.mark.parametrize("caller", [OPERATOR, None, APPROVER + "-2", APPROVER.upper()])
def test_only_listed_approvers_can_decide(waiting, api, sfn, store, caller):
    assert api(waiting.run_id, caller=caller).status_code == 403
    assert api("no-such-run", caller=caller).status_code == 403  # existence is not revealed
    assert sfn.calls == []
    step = store.get_run(waiting.run_id, consistent=True).steps[2]
    assert step.status is StepStatus.AWAITING_APPROVAL


def test_nobody_can_approve_by_default(waiting, store, sfn):
    app = create_app(store, StepFunctionsExecutor(sfn, "arn", store))
    app.dependency_overrides[get_caller] = lambda: APPROVER
    path = f"/runs/{waiting.run_id}/steps/publish/approval"
    assert TestClient(app).post(path, json={"decision": "approve"}).status_code == 403


def test_approval_covers_only_the_waiting_step(waiting, api, sfn):
    assert api(waiting.run_id, step_id="collect").status_code == 409
    assert api(waiting.run_id, step_id="nope").status_code == 404
    assert api("no-such-run").status_code == 404
    assert api(waiting.run_id, decision="maybe").status_code == 422
    assert sfn.calls == []


def test_decision_cannot_be_changed(waiting, api, sfn):
    assert api(waiting.run_id, decision="approve").status_code == 200
    assert api(waiting.run_id, decision="reject").status_code == 409
    assert [name for name, _ in sfn.calls] == ["success"]


def test_lost_callback_is_repaired_by_repeating_the_decision(waiting, api, sfn):
    sfn.fail_with = "ThrottlingException"
    assert api(waiting.run_id).status_code == 502
    assert sfn.calls == []
    assert api(waiting.run_id).status_code == 200
    assert [name for name, _ in sfn.calls] == ["success"]


def test_step_does_not_run_without_an_approval_even_if_invoked(run, store, artefacts, settings):
    for step_id in ("collect", "quality"):
        worker.run_step(run.run_id, step_id, store, artefacts, 60.0)
    out = worker.run_step(run.run_id, "publish", store, artefacts, 60.0)  # gate skipped
    assert out["status"] == "failed"
    step = store.get_run(run.run_id, consistent=True).steps[2]
    assert step.error.type == "ApprovalRequiredError"
    assert _published(settings) == []


def test_waiting_step_cannot_be_claimed(waiting, store, artefacts):
    with pytest.raises(worker.DuplicateDeliveryError):
        worker.run_step(waiting.run_id, "publish", store, artefacts, 60.0)


def test_waiting_time_does_not_use_up_the_run_deadline(waiting, store):
    run = store.get_run(waiting.run_id, consistent=True)
    now = run.steps[2].approval.requested_at + timedelta(hours=5)
    store.decide_approval(run, 2, "approve", APPROVER, now)
    after = store.get_run(waiting.run_id, consistent=True)
    assert after.deadline_at == run.deadline_at + timedelta(hours=5)


def test_callback_token_is_never_returned(waiting, api, store):
    assert store.approval_token(waiting.run_id) == "secret-token"
    assert "secret-token" not in store.get_run(waiting.run_id, consistent=True).model_dump_json()
    assert "secret-token" not in api(waiting.run_id).text


def test_caller_comes_from_the_gateway_context_not_from_headers():
    event = {"requestContext": {"authorizer": {"iam": {"userArn": APPROVER}}}}
    spoofed = [(b"x-user-arn", APPROVER.encode())]
    assert get_caller(SimpleNamespace(scope={"aws.event": event})) == APPROVER
    assert get_caller(SimpleNamespace(scope={"headers": spoofed})) is None
    assert get_caller(SimpleNamespace(scope={"aws.event": json.loads("{}")})) is None
