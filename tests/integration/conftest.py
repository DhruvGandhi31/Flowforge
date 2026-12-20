"""AWS fixtures (moto) for the deployed-path code. Tables mirror infra/terraform/app/storage.tf."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from moto import mock_aws

from flowforge_schema import RegisteredWorkflow, RunRecord, parse_spec
from flowforge_worker.handler import finalize, run_step
from flowforge_worker.settings import Settings
from flowforge_worker.store import ALL_RUNS_INDEX, BY_WORKFLOW_INDEX, ArtefactStore, DynamoStore

REGION = "ap-southeast-2"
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


@pytest.fixture
def aws(monkeypatch) -> Iterator[None]:
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(key, "moto-fake")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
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
    """Do what the state machine does: steps in order, stop at the first failure, finalize."""

    def run(run_id: str, **step_kwargs: Any) -> RunRecord:
        record = store.get_run(run_id, consistent=True)
        assert record is not None
        failure = None
        for step in record.steps:
            outcome = run_step(run_id, step.step_id, store, artefacts, 60.0, **step_kwargs)
            if outcome["status"] != "succeeded":
                error = "StepTimedOut" if outcome["status"] == "timed_out" else "StepFailed"
                failure = {"Error": error, "Cause": "from the Map iteration"}
                break
        finalize(run_id, failure, store)
        final = store.get_run(run_id, consistent=True)
        assert final is not None
        return final

    return run
