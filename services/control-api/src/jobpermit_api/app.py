"""JobPermit control API: register immutable workflow versions, submit runs, read run history.

``POST /runs`` stores a ``pending`` run record, then hands it to the executor. Deployed, that
starts a Step Functions execution and returns ``pending``; locally the run finishes inside the
request. Clients poll ``GET /runs/{run_id}`` either way.
An ``Idempotency-Key`` header makes a repeated submission return the first run.
Deployed behind API Gateway IAM auth until Milestone 4 adds Cognito groups and role checks. Until
then approvers are an explicit allowlist of IAM identities; with none configured nobody can approve.
"""

import logging
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Annotated, Any, cast

from botocore.exceptions import ClientError
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
)

from jobpermit_api.executor import Executor, LocalExecutor, ResumeError
from jobpermit_api.models import (
    ApprovalRequest,
    ErrorResponse,
    RegisteredWorkflow,
    RegisterWorkflowRequest,
    SpecErrorResponse,
    SubmitRunRequest,
    WorkflowSummary,
)
from jobpermit_api.schedules import NoSchedules, ScheduleRejectedError, Schedules
from jobpermit_api.store import InMemoryStore, Store, VersionConflictError
from jobpermit_api.submission import IdempotencyConflictError, submit
from jobpermit_schema import NAME_PATTERN, RunRecord, SpecValidationError, parse_spec
from jobpermit_worker.store import ApprovalStateError

logger = logging.getLogger("jobpermit.api")


def get_store(request: Request) -> Store:
    return cast(Store, request.app.state.store)


def get_executor(request: Request) -> Executor:
    return cast(Executor, request.app.state.executor)


def get_schedules(request: Request) -> Schedules:
    return cast(Schedules, request.app.state.schedules)


def get_caller(request: Request) -> str | None:
    """IAM identity verified by API Gateway. None when there is no gateway (local use)."""
    context = request.scope.get("aws.event", {}).get("requestContext", {})
    arn = ((context.get("authorizer") or {}).get("iam") or {}).get("userArn")
    return str(arn) if arn else None


def require_approver(request: Request, caller: Annotated[str | None, Depends(get_caller)]) -> str:
    if caller is None or caller not in request.app.state.approvers:
        raise HTTPException(status_code=403, detail="caller is not an approver")
    return caller


CallerDep = Annotated[str | None, Depends(get_caller)]
ApproverDep = Annotated[str, Depends(require_approver)]
StoreDep = Annotated[Store, Depends(get_store)]
ExecutorDep = Annotated[Executor, Depends(get_executor)]
SchedulesDep = Annotated[Schedules, Depends(get_schedules)]
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}

router = APIRouter()


@router.post(
    "/workflows",
    status_code=201,
    responses={
        200: {"model": RegisteredWorkflow, "description": "Identical version already registered"},
        409: {"model": ErrorResponse, "description": "Version exists with different content"},
        422: {"model": SpecErrorResponse, "description": "Spec or schedule is invalid"},
        502: {"model": ErrorResponse, "description": "Registered, but the schedule was not set"},
    },
)
def register_workflow(
    body: RegisterWorkflowRequest, response: Response, store: StoreDep, schedules: SchedulesDep
) -> RegisteredWorkflow:
    try:
        spec = parse_spec(body.spec_yaml)
    except SpecValidationError as exc:
        detail = {
            "message": "invalid workflow spec",
            "issues": [i.model_dump() for i in exc.issues],
        }
        raise HTTPException(status_code=422, detail=detail) from None
    candidate = RegisteredWorkflow(
        name=spec.name,
        version=spec.version,
        digest=spec.digest(),
        trigger_type=spec.trigger_type,
        registered_at=datetime.now(UTC),
        spec=spec,
        spec_yaml=body.spec_yaml,
    )
    try:
        stored, created = store.put_workflow(candidate)
    except VersionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    _sync_schedule(store, schedules, stored)
    if not created:
        response.status_code = 200
    return stored


def _sync_schedule(store: Store, schedules: Schedules, stored: RegisteredWorkflow) -> None:
    """Also runs when identical content is registered again, which repairs a failed sync."""
    try:
        schedules.sync(store.latest_workflow(stored.name) or stored)
    except ScheduleRejectedError as exc:
        issue = {"loc": "trigger.schedule", "msg": f"rejected by the scheduler: {exc}"}
        message = "version is registered but will not run on schedule; register a new version"
        detail = {"message": message, "issues": [issue]}
        raise HTTPException(status_code=422, detail=detail) from None
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        logger.error("schedule sync failed", extra={"workflow": stored.name, "error": code})
        detail_text = "version is registered but its schedule was not set; register it again"
        raise HTTPException(status_code=502, detail=detail_text) from None


@router.get("/workflows")
def list_workflows(store: StoreDep) -> list[WorkflowSummary]:
    return [WorkflowSummary.model_validate(w, from_attributes=True) for w in store.list_workflows()]


@router.get("/workflows/{name}/versions/{version}", responses=NOT_FOUND)
def get_workflow(
    name: Annotated[str, Path(pattern=NAME_PATTERN)],
    version: Annotated[int, Path(ge=1)],
    store: StoreDep,
) -> RegisteredWorkflow:
    workflow = store.get_workflow(name, version)
    if workflow is None:
        raise HTTPException(status_code=404, detail="workflow version not found")
    return workflow


@router.post(
    "/runs",
    status_code=202,
    responses={
        **NOT_FOUND,
        200: {"model": RunRecord, "description": "This idempotency key already created this run"},
        409: {"model": ErrorResponse, "description": "Key was used with a different payload"},
    },
)
def submit_run(
    body: SubmitRunRequest,
    response: Response,
    store: StoreDep,
    execute: ExecutorDep,
    caller: CallerDep,
    idempotency_key: Annotated[str | None, Header(pattern=r"^[\x21-\x7e]{1,128}$")] = None,
) -> RunRecord:
    workflow = store.get_workflow(body.workflow, body.version)
    if workflow is None:
        raise HTTPException(status_code=404, detail="workflow version not found")
    try:
        run, created = submit(
            store, execute, workflow, "manual", key=idempotency_key, caller=caller
        )
    except IdempotencyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if not created:
        response.status_code = 200
    extra = {"run_id": run.run_id, "workflow": run.workflow_name, "status": run.status}
    message = "run submitted" if created else "duplicate submission"
    logger.info(message, extra={**extra, "workflow_version": run.workflow_version})
    return run


@router.get("/runs")
def list_runs(
    store: StoreDep,
    workflow: Annotated[str | None, Query(pattern=NAME_PATTERN)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[RunRecord]:
    return store.list_runs(workflow=workflow, limit=limit)


@router.get("/runs/{run_id}", responses=NOT_FOUND)
def get_run(run_id: Annotated[str, Path(max_length=64)], store: StoreDep) -> RunRecord:
    run = store.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    return run


@router.post(
    "/runs/{run_id}/steps/{step_id}/approval",
    responses={
        **NOT_FOUND,
        403: {"model": ErrorResponse, "description": "Caller is not an approver"},
        409: {"model": ErrorResponse, "description": "Step is not awaiting approval"},
        502: {"model": ErrorResponse, "description": "Decision stored; send it again to resume"},
    },
)
def decide_approval(
    run_id: Annotated[str, Path(max_length=64)],
    step_id: Annotated[str, Path(max_length=63)],
    body: ApprovalRequest,
    approver: ApproverDep,  # checked before the run is looked up
    store: StoreDep,
    execute: ExecutorDep,
) -> RunRecord:
    run = store.get_run(run_id, consistent=True)
    index = (
        next((i for i, s in enumerate(run.steps) if s.step_id == step_id), None) if run else None
    )
    if run is None or index is None:
        raise HTTPException(status_code=404, detail="run or step not found")
    try:
        execute.decide(run, index, body.decision, approver)
    except ApprovalStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ResumeError:
        detail = "decision stored but the run did not resume; send the same decision again"
        raise HTTPException(status_code=502, detail=detail) from None
    extra = {"run_id": run_id, "workflow": run.workflow_name, "step_id": step_id}
    logger.info("approval decided", extra={**extra, "decision": body.decision, "caller": approver})
    return store.get_run(run_id, consistent=True) or run


def create_app(
    store: Store | None = None,
    executor: Executor | None = None,
    schedules: Schedules | None = None,
    approvers: Collection[str] = (),
) -> FastAPI:
    """Defaults to the in-memory store and in-process execution (local use and tests)."""
    store = store or InMemoryStore()
    if executor is None:
        if not isinstance(store, InMemoryStore):
            raise ValueError("pass an executor when using a persistent store")
        executor = LocalExecutor(store)
    app = FastAPI(title="JobPermit control API", version="0.3.0")
    app.state.store = store
    app.state.executor = executor
    app.state.schedules = schedules or NoSchedules()
    app.state.approvers = frozenset(approvers)
    app.include_router(router)
    return app
