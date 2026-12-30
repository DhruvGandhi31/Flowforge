"""DynamoDB registry and run store, S3 artefact store (the deployed persistence layer).

Tables (see infra/terraform/app/storage.tf):
- workflows: PK ``name`` (S), SK ``version`` (N). The spec is kept as canonical JSON plus the YAML.
- runs: PK ``run_id`` (S). GSIs ``by_workflow`` (workflow_name, submitted_key) and ``all_runs``
  (kind, submitted_key) serve newest-first listings.

Every state change is a conditional write: versions are insert-only, a run is created once, a
step only moves pending -> (awaiting approval -> pending) -> running -> terminal, a retry takes a
running step over only with a higher attempt number, a finished run is never reopened, and the run's
model-call counter never passes the policy limit. Deliveries are at-least-once; the conditions
turn duplicates into refusals instead of double execution. Nothing here is exactly-once.
"""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, Self

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

from flowforge_schema import (
    Approval,
    RegisteredWorkflow,
    RunError,
    RunRecord,
    StepResult,
    WorkflowSpec,
)
from flowforge_worker.model import ModelBudgetExceededError, ModelClient
from flowforge_worker.settings import Settings
from flowforge_worker.tasks import TransientTaskError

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


class ApprovalStateError(Exception):
    """The step is not awaiting a decision, or was already decided differently."""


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

    def latest_workflow(self, name: str) -> RegisteredWorkflow | None:
        response = self._workflows.query(
            KeyConditionExpression=Key("name").eq(name),
            ScanIndexForward=False,
            Limit=1,
            ConsistentRead=True,
        )
        return next((_workflow_from_item(item) for item in response["Items"]), None)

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

    def claim_step(self, run_id: str, index: int, now: datetime, attempt: int = 1) -> None:
        """pending -> running, only if the run itself is still open.

        A step already ``running`` can be claimed only by a higher attempt: Step Functions
        retries after the earlier invocation failed, and that earlier attempt is fenced off by
        the attempt number in ``finish_step``.
        """
        self._step_update(
            run_id,
            update=(
                f"SET steps[{index}].#st = :running, steps[{index}].started_at = :now, "
                f"steps[{index}].attempts = :attempt, "
                "#st = :running, started_at = if_not_exists(started_at, :now)"
            ),
            condition=(
                f"(steps[{index}].#st = :pending OR "
                f"(steps[{index}].#st = :running AND steps[{index}].attempts < :attempt)) "
                "AND #st IN (:pending, :running)"
            ),
            values={
                ":running": "running",
                ":pending": "pending",
                ":now": iso(now),
                ":attempt": attempt,
            },
        )

    def finish_step(self, run_id: str, index: int, result: StepResult) -> None:
        """running -> terminal, only for the attempt that holds the step."""
        self._step_update(
            run_id,
            update=f"SET steps[{index}] = :result",
            condition=f"steps[{index}].#st = :running AND steps[{index}].attempts = :attempt",
            values={
                ":result": result.model_dump(mode="json", exclude_none=True),
                ":running": "running",
                ":attempt": result.attempts,
            },
        )

    def request_approval(self, run_id: str, index: int, token: str, now: datetime) -> None:
        """pending -> awaiting_approval, keeping the callback token.

        The token is a separate attribute, never part of ``RunRecord``, so no API response can
        contain it.
        """
        self._step_update(
            run_id,
            update=(
                f"SET steps[{index}].#st = :awaiting, steps[{index}].approval = :approval, "
                "approval_token = :token, #st = :running"
            ),
            condition=(
                f"steps[{index}].#st = :pending "
                f"AND attribute_not_exists(steps[{index}].approval) AND #st IN (:pending, :running)"
            ),
            values={
                ":awaiting": "awaiting_approval",
                ":approval": Approval(requested_at=now).model_dump(mode="json", exclude_none=True),
                ":token": token,
                ":pending": "pending",
                ":running": "running",
            },
        )

    # --- approvals: control API ----------------------------------------------------------------

    def decide_approval(
        self,
        run: RunRecord,
        index: int,
        decision: Literal["approve", "reject"],
        decided_by: str,
        now: datetime,
    ) -> None:
        """Record one decision. Approving makes the step claimable and gives the run back the
        time it spent waiting; rejecting fails the step."""
        step = run.steps[index]
        if step.approval is None:
            raise ApprovalStateError("step is not awaiting approval")
        approval = step.approval.model_copy(
            update={"decision": decision, "decided_by": decided_by, "decided_at": now}
        )
        values: dict[str, Any] = {
            ":approval": approval.model_dump(mode="json", exclude_none=True),
            ":awaiting": "awaiting_approval",
            ":running": "running",
        }
        update = f"SET steps[{index}].approval = :approval, steps[{index}].#st = :next"
        if decision == "approve":
            waited = max(now - step.approval.requested_at, timedelta(0))
            values |= {":next": "pending", ":deadline": iso((run.deadline_at or now) + waited)}
            update += ", deadline_at = :deadline"
        else:
            error = RunError(
                type="ApprovalRejected", message="rejected by the approver", step_id=step.step_id
            )
            values |= {":next": "failed", ":now": iso(now), ":error": error.model_dump()}
            update += f", steps[{index}].finished_at = :now, steps[{index}].#err = :error"
        try:
            self._step_update(
                run.run_id,
                update=update,
                condition=f"steps[{index}].#st = :awaiting AND #st = :running",
                values=values,
                names=STATUS if decision == "approve" else {**STATUS, "#err": "error"},
            )
        except StepStateError:
            raise ApprovalStateError("step is not awaiting approval") from None

    def approval_token(self, run_id: str) -> str | None:
        response = self._runs.get_item(
            Key={"run_id": run_id}, ConsistentRead=True, ProjectionExpression="approval_token"
        )
        token = response.get("Item", {}).get("approval_token")
        return str(token) if token else None

    def _step_update(
        self,
        run_id: str,
        update: str,
        condition: str,
        values: dict[str, Any],
        names: dict[str, str] = STATUS,
    ) -> None:
        try:
            self._runs.update_item(
                Key={"run_id": run_id},
                UpdateExpression=update,
                ConditionExpression=condition,
                ExpressionAttributeNames=names,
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
        return self._put(self.key(run_id, step_id), output)

    def publish(self, run_id: str, step_id: str, document: dict[str, Any]) -> str:
        """The ``Publisher`` for approved steps: outside ``runs/``, so it does not expire."""
        key = self._put(f"published/{run_id}/{step_id}.json", document)
        return f"s3://{self._bucket}/{key}"

    def _put(self, key: str, document: dict[str, Any]) -> str:
        body = json.dumps(document, separators=(",", ":")).encode("utf-8")
        try:
            self._s3.put_object(
                Bucket=self._bucket, Key=key, Body=body, ContentType="application/json"
            )
        except (ClientError, BotoCoreError):
            raise TransientTaskError("could not write to the artefact bucket") from None
        return key

    def read(self, run_id: str, step_id: str) -> dict[str, Any]:
        try:
            response = self._s3.get_object(Bucket=self._bucket, Key=self.key(run_id, step_id))
            data: dict[str, Any] = json.loads(response["Body"].read())
        except (ClientError, BotoCoreError):
            raise TransientTaskError("could not read upstream output") from None
        return data
