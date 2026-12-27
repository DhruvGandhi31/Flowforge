"""DynamoDB registry and run store, S3 artefact store (the deployed persistence layer).

Tables (see infra/terraform/app/dynamodb.tf):
- workflows: PK ``name`` (S), SK ``version`` (N). The spec is kept as canonical JSON plus the YAML.
- runs: PK ``run_id`` (S). GSIs ``by_workflow`` (workflow_name, submitted_key) and ``all_runs``
  (kind, submitted_key) serve newest-first listings.

Every state change is a conditional write: versions are insert-only, a run is created once, a
step only moves pending -> running -> terminal, a finished run is never reopened, and the run's
model-call counter never passes the policy limit. Deliveries are at-least-once; the conditions
turn duplicates into refusals instead of double execution. Nothing here is exactly-once.
"""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Final, Self

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from flowforge_schema import RegisteredWorkflow, RunRecord, StepResult, WorkflowSpec
from flowforge_worker.model import ModelBudgetExceededError, ModelClient
from flowforge_worker.settings import Settings

RUN_KIND: Final = "run"
BY_WORKFLOW_INDEX: Final = "by_workflow"
ALL_RUNS_INDEX: Final = "all_runs"
STATUS = {"#st": "status"}


class VersionConflictError(Exception):
    @classmethod
    def for_version(cls, name: str, version: int) -> Self:
        return cls(
            f"workflow '{name}' version {version} is already registered with different content; "
            "register a new version instead"
        )


class RunExistsError(Exception):
    pass


class StepStateError(Exception):
    """A conditional step transition was refused: the step was not in the expected state."""


def iso(moment: datetime) -> str:
    """Fixed-width UTC timestamp, so string order is time order (used as a sort key)."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _conditional_failure(exc: ClientError) -> bool:
    return bool(exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException")


def _workflow_item(wf: RegisteredWorkflow) -> dict[str, Any]:
    return {
        "name": wf.name,
        "version": wf.version,
        "digest": wf.digest,
        "trigger_type": wf.trigger_type,
        "registered_at": iso(wf.registered_at),
        "spec_json": wf.spec.model_dump_json(),
        "spec_yaml": wf.spec_yaml,
    }


def _workflow_from_item(item: dict[str, Any]) -> RegisteredWorkflow:
    return RegisteredWorkflow(
        name=item["name"],
        version=int(item["version"]),
        digest=item["digest"],
        trigger_type=item["trigger_type"],
        registered_at=datetime.fromisoformat(item["registered_at"]),
        spec=WorkflowSpec.model_validate_json(item["spec_json"]),  # re-validated on every load
        spec_yaml=item["spec_yaml"],
    )


def _run_item(run: RunRecord) -> dict[str, Any]:
    item = run.model_dump(mode="json", exclude_none=True)
    return {**item, "kind": RUN_KIND, "submitted_key": iso(run.submitted_at)}


def _run_from_item(item: dict[str, Any]) -> RunRecord:
    return RunRecord.model_validate(item)  # DynamoDB numbers arrive as Decimal; lax ints accept


def _scan_all(table: Any) -> Iterator[dict[str, Any]]:  # noqa: ANN401 - boto3 is untyped
    kwargs: dict[str, Any] = {}
    while True:
        page = table.scan(**kwargs)
        yield from page["Items"]
        if "LastEvaluatedKey" not in page:
            return
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


class DynamoStore:
    def __init__(self, workflows_table: Any, runs_table: Any) -> None:  # noqa: ANN401
        self._workflows = workflows_table
        self._runs = runs_table

    @classmethod
    def from_settings(cls, settings: Settings, resource: Any = None) -> Self:  # noqa: ANN401
        resource = resource or boto3.resource("dynamodb")
        return cls(resource.Table(settings.workflows_table), resource.Table(settings.runs_table))

    # --- registry ------------------------------------------------------------------------------

    def put_workflow(self, wf: RegisteredWorkflow) -> tuple[RegisteredWorkflow, bool]:
        """Insert a new version. Returns (stored, created); identical content is a no-op."""
        try:
            self._workflows.put_item(
                Item=_workflow_item(wf),
                ConditionExpression="attribute_not_exists(#n)",
                ExpressionAttributeNames={"#n": "name"},
            )
        except ClientError as exc:
            if not _conditional_failure(exc):
                raise
        else:
            return wf, True
        existing = self.get_workflow(wf.name, wf.version, consistent=True)
        if existing is None:  # deleted between the two calls; nothing in the API deletes
            raise RuntimeError("workflow version vanished during registration")
        if existing.digest != wf.digest:
            raise VersionConflictError.for_version(wf.name, wf.version)
        return existing, False

    def get_workflow(
        self, name: str, version: int, consistent: bool = False
    ) -> RegisteredWorkflow | None:
        response = self._workflows.get_item(
            Key={"name": name, "version": version}, ConsistentRead=consistent
        )
        item = response.get("Item")
        return _workflow_from_item(item) if item else None

    def list_workflows(self) -> list[RegisteredWorkflow]:
        workflows = [_workflow_from_item(item) for item in _scan_all(self._workflows)]
        return sorted(workflows, key=lambda w: (w.name, w.version))

    # --- runs: control API ---------------------------------------------------------------------

    def create_run(self, run: RunRecord) -> None:
        try:
            self._runs.put_item(
                Item=_run_item(run), ConditionExpression="attribute_not_exists(run_id)"
            )
        except ClientError as exc:
            if _conditional_failure(exc):
                raise RunExistsError(run.run_id) from None
            raise

    def get_run(self, run_id: str, consistent: bool = False) -> RunRecord | None:
        item = self._runs.get_item(Key={"run_id": run_id}, ConsistentRead=consistent).get("Item")
        return _run_from_item(item) if item else None

    def list_runs(self, workflow: str | None = None, limit: int = 50) -> list[RunRecord]:
        if workflow is None:
            index, condition = ALL_RUNS_INDEX, Key("kind").eq(RUN_KIND)
        else:
            index, condition = BY_WORKFLOW_INDEX, Key("workflow_name").eq(workflow)
        response = self._runs.query(
            IndexName=index, KeyConditionExpression=condition, ScanIndexForward=False, Limit=limit
        )
        return [_run_from_item(item) for item in response["Items"]]

    # --- runs: worker --------------------------------------------------------------------------

    def claim_step(self, run_id: str, index: int, now: datetime) -> None:
        """pending -> running, only if the run itself is still open."""
        self._step_update(
            run_id,
            update=(
                f"SET steps[{index}].#st = :running, steps[{index}].started_at = :now, "
                "#st = :running, started_at = if_not_exists(started_at, :now)"
            ),
            condition=f"steps[{index}].#st = :pending AND #st IN (:pending, :running)",
            values={":running": "running", ":pending": "pending", ":now": iso(now)},
        )

    def finish_step(self, run_id: str, index: int, result: StepResult) -> None:
        """running -> terminal, recording the step result."""
        self._step_update(
            run_id,
            update=f"SET steps[{index}] = :result",
            condition=f"steps[{index}].#st = :running",
            values={
                ":result": result.model_dump(mode="json", exclude_none=True),
                ":running": "running",
            },
        )

    def _step_update(
        self, run_id: str, update: str, condition: str, values: dict[str, Any]
    ) -> None:
        try:
            self._runs.update_item(
                Key={"run_id": run_id},
                UpdateExpression=update,
                ConditionExpression=condition,
                ExpressionAttributeNames=STATUS,
                ExpressionAttributeValues=values,
            )
        except ClientError as exc:
            if _conditional_failure(exc):
                raise StepStateError(f"run {run_id}: step transition refused") from None
            raise

    def add_model_call(self, run_id: str, limit: int) -> None:
        try:
            self._runs.update_item(
                Key={"run_id": run_id},
                UpdateExpression="SET model_calls = model_calls + :one",
                ConditionExpression="model_calls < :limit",
                ExpressionAttributeValues={":one": 1, ":limit": limit},
            )
        except ClientError as exc:
            if _conditional_failure(exc):
                raise ModelBudgetExceededError(f"max_model_calls ({limit}) reached") from None
            raise

    def save_final(self, run: RunRecord) -> bool:
        """Write a finalized run unless the stored run is already terminal."""
        try:
            self._runs.put_item(
                Item=_run_item(run),
                ConditionExpression="#st IN (:pending, :running)",
                ExpressionAttributeNames=STATUS,
                ExpressionAttributeValues={":pending": "pending", ":running": "running"},
            )
        except ClientError as exc:
            if _conditional_failure(exc):
                return False
            raise
        return True


class DynamoBudget:
    """Per-run model-call budget shared across Lambda invocations."""

    def __init__(self, store: DynamoStore, run_id: str, limit: int, client: ModelClient) -> None:
        self._store = store
        self._run_id = run_id
        self._limit = limit
        self._client = client

    def call(self, prompt: str) -> str:
        self._store.add_model_call(self._run_id, self._limit)  # counted before the call
        return self._client(prompt)


class ArtefactStore:
    """Step outputs as JSON objects in S3, at a key derived from run and step id."""

    def __init__(self, s3_client: Any, bucket: str) -> None:  # noqa: ANN401
        self._s3 = s3_client
        self._bucket = bucket

    @classmethod
    def from_settings(cls, settings: Settings, client: Any = None) -> Self:  # noqa: ANN401
        return cls(client or boto3.client("s3"), settings.artefacts_bucket)

    @staticmethod
    def key(run_id: str, step_id: str) -> str:
        return f"runs/{run_id}/steps/{step_id}.json"

    def write(self, run_id: str, step_id: str, output: dict[str, Any]) -> str:
        key = self.key(run_id, step_id)
        body = json.dumps(output, separators=(",", ":")).encode("utf-8")
        self._s3.put_object(Bucket=self._bucket, Key=key, Body=body, ContentType="application/json")
        return key

    def read(self, run_id: str, step_id: str) -> dict[str, Any]:
        response = self._s3.get_object(Bucket=self._bucket, Key=self.key(run_id, step_id))
        data: dict[str, Any] = json.loads(response["Body"].read())
        return data
