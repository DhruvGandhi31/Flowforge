"""AWS fixtures (moto) for the deployed-path code. Tables mirror infra/terraform/app/storage.tf."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from functools import cache
from typing import Any

import boto3
import botocore.loaders
import botocore.session
import pytest
from moto import mock_aws

from flowforge_schema import TASK_CATALOGUE, RegisteredWorkflow, RunRecord, parse_spec
from flowforge_worker.handler import MAX_RETRIES, finalize, request_approval, run_step
from flowforge_worker.settings import Settings
from flowforge_worker.store import ALL_RUNS_INDEX, BY_WORKFLOW_INDEX, ArtefactStore, DynamoStore
from flowforge_worker.tasks import TransientTaskError

# botocore's service definitions are read-only files; share one loader instead of re-reading them
# from disk for every test (each mock_aws starts a new session).
_create_loader = cache(botocore.loaders.create_loader)


def _shared_loader(search_path_string: str | None = None) -> botocore.loaders.Loader:
    loader = _create_loader(search_path_string)
    loader.search_paths[:] = dict.fromkeys(loader.search_paths)  # every boto3 session appends one
    return loader


REGION = "ap-southeast-2"
TRIGGER_ARN = "arn:aws:lambda:ap-southeast-2:123456789012:function:flowforge-schedule-trigger"
SCHEDULER_ROLE_ARN = "arn:aws:iam::123456789012:role/flowforge-runtime-scheduler"
APPROVER = "arn:aws:iam::123456789012:user/approver"
SETTINGS = Settings(
    workflows_table="flowforge-workflows",
    runs_table="flowforge-runs",
    artefacts_bucket="flowforge-artefacts-test",
)


def _gsi(name: str, hash_key: str) -> dict[str, Any]:
    return {
        "IndexName": name,
        "KeySchema": [
            {"AttributeName": hash_key, "KeyType": "HASH"},
            {"AttributeName": "submitted_key", "KeyType": "RANGE"},
        ],
        "Projection": {"ProjectionType": "ALL"},
    }


class WorkerCrash(BaseException):
    """Injected into a task: escapes every handler, so the step never reports back."""


@pytest.fixture
def aws(monkeypatch) -> Iterator[None]:
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(key, "moto-fake")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setattr(botocore.session, "create_loader", _shared_loader)
    with mock_aws():
        yield


@pytest.fixture
def settings(aws, monkeypatch) -> Settings:
    dynamodb = boto3.client("dynamodb")
    dynamodb.create_table(
        TableName=SETTINGS.workflows_table,
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[
            {"AttributeName": "name", "KeyType": "HASH"},
            {"AttributeName": "version", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "name", "AttributeType": "S"},
            {"AttributeName": "version", "AttributeType": "N"},
        ],
    )
    dynamodb.create_table(
        TableName=SETTINGS.runs_table,
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": name, "AttributeType": "S"}
            for name in ("run_id", "workflow_name", "kind", "submitted_key")
        ],
        GlobalSecondaryIndexes=[
            _gsi(BY_WORKFLOW_INDEX, "workflow_name"),
            _gsi(ALL_RUNS_INDEX, "kind"),
        ],
    )
    boto3.client("s3").create_bucket(
        Bucket=SETTINGS.artefacts_bucket,
        CreateBucketConfiguration={"LocationConstraint": REGION},
    )
    monkeypatch.setenv("FLOWFORGE_WORKFLOWS_TABLE", SETTINGS.workflows_table)
    monkeypatch.setenv("FLOWFORGE_RUNS_TABLE", SETTINGS.runs_table)
    monkeypatch.setenv("FLOWFORGE_ARTEFACTS_BUCKET", SETTINGS.artefacts_bucket)
    monkeypatch.setenv("FLOWFORGE_SCHEDULE_GROUP", "flowforge-workflows")
    monkeypatch.setenv("FLOWFORGE_SCHEDULE_TARGET_ARN", TRIGGER_ARN)
    monkeypatch.setenv("FLOWFORGE_SCHEDULE_ROLE_ARN", SCHEDULER_ROLE_ARN)
    monkeypatch.setenv("FLOWFORGE_APPROVER_ARNS", APPROVER)
    return SETTINGS


@pytest.fixture
def store(settings) -> DynamoStore:
    return DynamoStore.from_settings(settings)


@pytest.fixture
def artefacts(settings) -> ArtefactStore:
    return ArtefactStore.from_settings(settings)


@pytest.fixture
def make_registered() -> Callable[[str], RegisteredWorkflow]:
    def build(spec_yaml: str) -> RegisteredWorkflow:
        spec = parse_spec(spec_yaml)
        return RegisteredWorkflow(
            name=spec.name,
            version=spec.version,
            digest=spec.digest(),
            trigger_type=spec.trigger_type,
            registered_at=datetime.now(UTC),
            spec=spec,
            spec_yaml=spec_yaml,
        )

    return build


@pytest.fixture
def drive(store, artefacts) -> Callable[..., RunRecord]:
    """Do what the state machine does: wait for approval, retry transient errors (without the
    backoff delay), stop at the first failure, finalize. ``decide`` acts as the approver."""

    def attempt_step(run_id: str, step_id: str, **kwargs: Any) -> tuple[str, str]:
        error = ""
        for retry_count in range(MAX_RETRIES + 1):
            try:
                outcome = run_step(
                    run_id, step_id, store, artefacts, 60.0, retry_count=retry_count, **kwargs
                )
            except TransientTaskError:
                error = "TransientTaskError"
            except WorkerCrash:
                error = "Lambda.Unknown"
            else:
                return outcome["status"], "StepFailed"
        return "failed", error

    def run(
        run_id: str, decide: Callable[[str, str], None] | None = None, **step_kwargs: Any
    ) -> RunRecord:
        record = store.get_run(run_id, consistent=True)
        assert record is not None
        failure = None
        for step in record.steps:
            if TASK_CATALOGUE[step.task].side_effect:
                request_approval(run_id, step.step_id, "token-1", store)
                if decide is None:
                    failure = {"Error": "ApprovalTimedOut"}
                    break
                decide(run_id, step.step_id)
            status, error = attempt_step(run_id, step.step_id, **step_kwargs)
            if status != "succeeded":
                error = "StepTimedOut" if status == "timed_out" else error
                failure = {"Error": error, "Cause": "from the Map iteration"}
                break
        finalize(run_id, failure, store)
        final = store.get_run(run_id, consistent=True)
        assert final is not None
        return final

    return run
