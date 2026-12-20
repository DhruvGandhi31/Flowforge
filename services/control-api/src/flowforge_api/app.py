"""FlowForge control API: register immutable workflow versions, submit runs, read run history.

Milestone 1 runs workflows synchronously with the local runner, so ``POST /runs`` usually returns
a terminal status. From Milestone 2 the same endpoint starts a Step Functions execution and
returns ``pending``/``running``; clients must poll ``GET /runs/{run_id}`` either way.
No authentication yet: Cognito groups and server-side role checks arrive in Milestone 4.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Path, Query, Request, Response

from flowforge_api.models import (
    ErrorResponse,
    RegisteredWorkflow,
    RegisterWorkflowRequest,
    SpecErrorResponse,
    SubmitRunRequest,
    WorkflowSummary,
)
from flowforge_api.store import InMemoryStore, VersionConflictError
from flowforge_schema import (
    NAME_PATTERN,
    RunRecord,
    SpecValidationError,
    WorkflowSpec,
    parse_spec,
)
from flowforge_worker.runner import new_run_id, run_workflow

Executor = Callable[[WorkflowSpec, str], RunRecord]


def run_locally(spec: WorkflowSpec, run_id: str) -> RunRecord:
    return run_workflow(spec, run_id=run_id, trigger_type="manual")


def get_store(request: Request) -> InMemoryStore:
    return cast(InMemoryStore, request.app.state.store)


def get_executor(request: Request) -> Executor:
    return cast(Executor, request.app.state.executor)


StoreDep = Annotated[InMemoryStore, Depends(get_store)]
ExecutorDep = Annotated[Executor, Depends(get_executor)]
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}

router = APIRouter()


@router.post(
    "/workflows",
    status_code=201,
    responses={
        200: {"model": RegisteredWorkflow, "description": "Identical version already registered"},
        409: {"model": ErrorResponse, "description": "Version exists with different content"},
        422: {"model": SpecErrorResponse, "description": "Spec is invalid"},
    },
)
def register_workflow(
    body: RegisterWorkflowRequest, response: Response, store: StoreDep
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
    if not created:
        response.status_code = 200
    return stored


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


@router.post("/runs", status_code=202, responses=NOT_FOUND)
def submit_run(body: SubmitRunRequest, store: StoreDep, execute: ExecutorDep) -> RunRecord:
    workflow = store.get_workflow(body.workflow, body.version)
    if workflow is None:
        raise HTTPException(status_code=404, detail="workflow version not found")
    record = execute(workflow.spec, new_run_id())
    store.put_run(record)
    return record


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


def create_app(store: InMemoryStore | None = None, executor: Executor | None = None) -> FastAPI:
    app = FastAPI(title="FlowForge control API", version="0.1.0")
    app.state.store = store or InMemoryStore()
    app.state.executor = executor or run_locally
    app.include_router(router)
    return app
