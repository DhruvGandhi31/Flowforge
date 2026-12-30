"""Idempotent submission, EventBridge schedule sync and the schedule trigger."""

import json

import boto3
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from flowforge_api.app import create_app, get_caller
from flowforge_api.executor import StepFunctionsExecutor
from flowforge_api.schedule_handler import ScheduleEvent, trigger
from flowforge_api.schedules import EventBridgeSchedules
from flowforge_api.submission import run_id_for
from flowforge_schema import RunStatus
from flowforge_worker.runner import new_pending_run

from .conftest import SCHEDULER_ROLE_ARN, TRIGGER_ARN

GROUP = "flowforge-workflows"
RUN = {"workflow": "security-event-summary", "version": 1}


class FakeStepFunctions:
    def __init__(self):
        self.started = []
        self.error = None

    def start_execution(self, name, **kwargs):
        if self.error:
            raise ClientError({"Error": {"Code": self.error}}, "StartExecution")
        if name in self.started:
            raise ClientError({"Error": {"Code": "ExecutionAlreadyExists"}}, "StartExecution")
        self.started.append(name)


@pytest.fixture
def sfn():
    return FakeStepFunctions()


@pytest.fixture
def executor(store, sfn):
    return StepFunctionsExecutor(sfn, "arn", store)


@pytest.fixture
def scheduler(aws):
    client = boto3.client("scheduler")
    client.create_schedule_group(Name=GROUP)
    return client


@pytest.fixture
def client(store, executor, scheduler):
    schedules = EventBridgeSchedules(scheduler, GROUP, TRIGGER_ARN, SCHEDULER_ROLE_ARN)
    return TestClient(create_app(store, executor, schedules))


def _scheduled(text, version=1, expression="rate(1 hour)"):
    text = text.replace("version: 1", f"version: {version}")
    return text.replace("trigger: manual", f'trigger: {{schedule: "{expression}"}}')


def _register(client, text):
    return client.post("/workflows", json={"spec_yaml": text})


def _submit(client, key=None, body=RUN):
    return client.post("/runs", json=body, headers={"Idempotency-Key": key} if key else {})


# --- idempotency --------------------------------------------------------------------------------


def test_same_key_and_payload_is_one_run(client, store, sfn, example_yaml):
    _register(client, example_yaml)
    first, second = _submit(client, "key-1"), _submit(client, "key-1")
    assert (first.status_code, second.status_code) == (202, 200)
    assert first.json()["run_id"] == second.json()["run_id"]
    assert len(store.list_runs()) == 1
    assert sfn.started == [first.json()["run_id"]]


def test_same_key_with_another_payload_is_rejected(client, store, example_yaml):
    _register(client, example_yaml)
    _register(client, example_yaml.replace("version: 1", "version: 2"))
    _submit(client, "key-1")
    assert _submit(client, "key-1", {**RUN, "version": 2}).status_code == 409
    assert len(store.list_runs()) == 1


def test_without_a_key_every_submission_is_a_new_run(client, store, example_yaml):
    _register(client, example_yaml)
    assert _submit(client).json()["run_id"] != _submit(client).json()["run_id"]


def test_keys_are_scoped_to_the_caller(client, store, example_yaml):
    _register(client, example_yaml)
    ids = set()
    for caller in ("arn:a", "arn:b"):
        client.app.dependency_overrides[get_caller] = lambda caller=caller: caller
        ids.add(_submit(client, "key-1").json()["run_id"])
    assert len(ids) == 2


def test_malformed_key_is_rejected(client, example_yaml):
    _register(client, example_yaml)
    assert _submit(client, "x" * 129).status_code == 422
    assert _submit(client, "has space").status_code == 422


def test_replay_starts_a_run_whose_first_request_died(client, store, sfn, example_yaml):
    _register(client, example_yaml)
    spec = store.get_workflow("security-event-summary", 1).spec
    run_id = run_id_for("manual", None, "key-1")
    store.create_run(new_pending_run(spec, run_id, "manual"))  # stored, never started
    assert _submit(client, "key-1").status_code == 200
    assert sfn.started == [run_id]


def test_failed_restart_on_replay_does_not_close_the_run(client, store, sfn, example_yaml):
    _register(client, example_yaml)
    run_id = _submit(client, "key-1").json()["run_id"]
    sfn.error = "ThrottlingException"  # the first start worked, so the run must stay open
    assert _submit(client, "key-1").json()["status"] == "pending"
    assert store.get_run(run_id, consistent=True).status is RunStatus.PENDING


def test_local_app_honours_the_key(example_yaml):
    local = TestClient(create_app())
    _register(local, example_yaml)
    first, second = _submit(local, "key-1"), _submit(local, "key-1")
    assert second.status_code == 200
    assert first.json() == second.json()


# --- schedules ----------------------------------------------------------------------------------


def test_registering_a_scheduled_version_creates_its_schedule(client, scheduler, example_yaml):
    assert _register(client, _scheduled(example_yaml)).status_code == 201
    schedule = scheduler.get_schedule(Name="security-event-summary", GroupName=GROUP)
    assert schedule["ScheduleExpression"] == "rate(1 hour)"
    assert schedule["Target"]["Arn"] == TRIGGER_ARN
    assert schedule["Target"]["RoleArn"] == SCHEDULER_ROLE_ARN
    assert json.loads(schedule["Target"]["Input"]) == {
        **RUN,
        "scheduled_time": "<aws.scheduler.scheduled-time>",
    }


def test_schedule_follows_the_latest_version(client, scheduler, example_yaml):
    def current():
        found = scheduler.list_schedules(GroupName=GROUP)["Schedules"]
        if not found:
            return None
        schedule = scheduler.get_schedule(Name=found[0]["Name"], GroupName=GROUP)
        return json.loads(schedule["Target"]["Input"])["version"]

    _register(client, _scheduled(example_yaml, 2))
    _register(client, _scheduled(example_yaml, 1, "rate(5 minutes)"))  # older: must not win
    assert current() == 2
    _register(client, _scheduled(example_yaml, 3, "cron(0 9 * * ? *)"))
    assert current() == 3
    _register(client, example_yaml.replace("version: 1", "version: 4"))  # manual again
    assert current() is None


class _BrokenScheduler:
    def __init__(self, code):
        self.code = code

    def update_schedule(self, **kwargs):
        raise ClientError({"Error": {"Code": self.code}}, "UpdateSchedule")


@pytest.mark.parametrize(
    ("code", "status"), [("ValidationException", 422), ("ThrottlingException", 502)]
)
def test_scheduler_errors_are_reported_and_repairable(
    store, executor, scheduler, client, example_yaml, code, status
):
    broken = EventBridgeSchedules(_BrokenScheduler(code), GROUP, TRIGGER_ARN, SCHEDULER_ROLE_ARN)
    text = _scheduled(example_yaml)
    assert _register(TestClient(create_app(store, executor, broken)), text).status_code == status
    assert _register(client, text).status_code == 200  # registering again sets the schedule
    assert len(scheduler.list_schedules(GroupName=GROUP)["Schedules"]) == 1


def test_duplicate_schedule_delivery_is_one_run(client, store, executor, sfn, example_yaml):
    _register(client, _scheduled(example_yaml))
    event = ScheduleEvent(**RUN, scheduled_time="2026-12-28T09:00:00Z")
    first, second = trigger(event, store, executor), trigger(event, store, executor)
    later = event.model_copy(update={"scheduled_time": "2026-12-28T10:00:00Z"})
    third = trigger(later, store, executor)
    assert first["run_id"] == second["run_id"] != third["run_id"]
    assert (first["created"], second["created"]) == (True, False)
    runs = store.list_runs()
    assert len(runs) == len(sfn.started) == 2
    assert {r.trigger_type for r in runs} == {"schedule"}


def test_schedule_for_an_unknown_version_fails_loudly(store, executor):
    event = ScheduleEvent(**RUN, scheduled_time="2026-12-28T09:00:00Z")
    with pytest.raises(LookupError):
        trigger(event, store, executor)
