"""Deployed API wiring against moto: DynamoStore + Step Functions executor + Lambda entry point."""

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from fastapi.testclient import TestClient

from jobpermit_api.app import create_app
from jobpermit_api.executor import StepFunctionsExecutor
from jobpermit_schema import RunStatus, StepStatus

ASL = Path(__file__).resolve().parents[2] / "infra/terraform/app/state_machine.asl.json"
FAKE_WORKER = "arn:aws:lambda:ap-southeast-2:123456789012:function:jobpermit-worker"


@pytest.fixture
def state_machine_arn(settings, monkeypatch) -> str:
    definition = ASL.read_text(encoding="utf-8").replace("${worker_function_arn}", FAKE_WORKER)
    arn = boto3.client("stepfunctions").create_state_machine(
        name="jobpermit-run-executor",
        definition=definition,
        roleArn="arn:aws:iam::123456789012:role/jobpermit-runtime-step-functions",
    )["stateMachineArn"]
    monkeypatch.setenv("JOBPERMIT_STATE_MACHINE_ARN", arn)
    return arn


@pytest.fixture
def client(store, state_machine_arn) -> TestClient:
    executor = StepFunctionsExecutor(boto3.client("stepfunctions"), state_machine_arn, store)
    return TestClient(create_app(store=store, executor=executor))


def test_submit_stores_pending_run_and_starts_named_execution(
    client, example_yaml, state_machine_arn
):
    assert client.post("/workflows", json={"spec_yaml": example_yaml}).status_code == 201
    response = client.post("/runs", json={"workflow": "security-event-summary", "version": 1})
    assert response.status_code == 202
    run = response.json()
    assert run["status"] == "pending"
    assert [s["status"] for s in run["steps"]] == ["pending", "pending"]
    assert run["deadline_at"] is not None
    assert client.get(f"/runs/{run['run_id']}").json() == run

    execution = boto3.client("stepfunctions").describe_execution(
        executionArn=state_machine_arn.replace(":stateMachine:", ":execution:")
        + f":{run['run_id']}"
    )
    assert json.loads(execution["input"]) == {
        "run_id": run["run_id"],
        "steps": [
            {"step_id": "collect", "needs_approval": False},
            {"step_id": "summarise", "needs_approval": False},
        ],
    }


def test_failed_start_closes_the_run_instead_of_leaving_it_pending(store, example_yaml):
    missing = "arn:aws:states:ap-southeast-2:123456789012:stateMachine:does-not-exist"
    executor = StepFunctionsExecutor(boto3.client("stepfunctions"), missing, store)
    client = TestClient(create_app(store=store, executor=executor))
    client.post("/workflows", json={"spec_yaml": example_yaml})
    run = client.post("/runs", json={"workflow": "security-event-summary", "version": 1}).json()
    assert run["status"] == "failed"
    assert run["error"]["type"] == "StartExecutionFailed"
    stored = store.get_run(run["run_id"], consistent=True)
    assert stored.status is RunStatus.FAILED
    assert {s.status for s in stored.steps} == {StepStatus.SKIPPED}


def test_registry_conflict_is_409_with_dynamodb(client, example_yaml):
    client.post("/workflows", json={"spec_yaml": example_yaml})
    changed = example_yaml.replace("max_model_calls: 3", "max_model_calls: 4")
    assert client.post("/workflows", json={"spec_yaml": changed}).status_code == 409


def test_persistent_store_requires_an_explicit_executor(store):
    with pytest.raises(ValueError, match="pass an executor"):
        create_app(store=store)


def _http_event(method: str, path: str, body: object = None) -> dict:
    return {
        "version": "2.0",
        "routeKey": "ANY /{proxy+}",
        "rawPath": path,
        "rawQueryString": "",
        "headers": {"content-type": "application/json", "host": "api.example.com"},
        "requestContext": {
            "accountId": "123456789012",
            "apiId": "api",
            "domainName": "api.example.com",
            "http": {
                "method": method,
                "path": path,
                "protocol": "HTTP/1.1",
                "sourceIp": "192.0.2.1",
                "userAgent": "pytest",
            },
            "requestId": "req-1",
            "routeKey": "ANY /{proxy+}",
            "stage": "$default",
        },
        "body": json.dumps(body) if body is not None else None,
        "isBase64Encoded": False,
    }


def test_lambda_entry_point_serves_the_api(state_machine_arn, example_yaml):
    sys.modules.pop("jobpermit_api.lambda_handler", None)
    module = importlib.import_module("jobpermit_api.lambda_handler")
    context = SimpleNamespace()

    created = module.handler(
        _http_event("POST", "/workflows", {"spec_yaml": example_yaml}), context
    )
    assert created["statusCode"] == 201
    submitted = module.handler(
        _http_event("POST", "/runs", {"workflow": "security-event-summary", "version": 1}), context
    )
    assert submitted["statusCode"] == 202
    assert json.loads(submitted["body"])["status"] == "pending"
    missing = module.handler(_http_event("GET", "/runs/nope"), context)
    assert missing["statusCode"] == 404
    sys.modules.pop("jobpermit_api.lambda_handler", None)
