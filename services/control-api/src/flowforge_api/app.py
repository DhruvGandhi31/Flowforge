"""FlowForge control API: register immutable workflow versions, submit runs, read run history.

``POST /runs`` stores a ``pending`` run record, then hands it to the executor. Deployed, that
starts a Step Functions execution and returns ``pending``; locally the run finishes inside the
request. Clients poll ``GET /runs/{run_id}`` either way.
Deployed behind API Gateway IAM auth until Milestone 4 adds Cognito groups and role checks.
"""

import logging
from datetime import UTC, datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Path, Query, Request, Response

from flowforge_api.executor import Executor, LocalExecutor
from flowforge_api.models import (
    ErrorResponse,
    RegisteredWorkflow,
    RegisterWorkflowRequest,
    SpecErrorResponse,
    SubmitRunRequest,
    WorkflowSummary,
)
from flowforge_api.store import InMemoryStore, Store, VersionConflictError
from flowforge_schema import NAME_PATTERN, RunRecord, SpecValidationError, parse_spec
from flowforge_worker.runner import new_pending_run, new_run_id

logger = logging.getLogger("flowforge.api")


def get_store(request: Request) -> Store:
    return cast(Store, request.app.state.store)


def get_executor(request: Request) -> Executor:
    return cast(Executor, request.app.state.executor)


StoreDep = Annotated[Store, Depends(get_store)]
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
    run = new_pending_run(workflow.spec, new_run_id(), trigger_type="manual")
    store.create_run(run)
    record = execute.start(workflow.spec, run)
    extra = {"run_id": run.run_id, "workflow": run.workflow_name, "status": record.status}
    logger.info("run submitted", extra={**extra, "workflow_version": run.workflow_version})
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


def create_app(store: Store | None = None, executor: Executor | None = None) -> FastAPI:
    """Defaults to the in-memory store and in-process execution (local use and tests)."""
    store = store or InMemoryStore()
    if executor is None:
        if not isinstance(store, InMemoryStore):
            raise ValueError("pass an executor when using a persistent store")
        executor = LocalExecutor(store)
    app = FastAPI(title="FlowForge control API", version="0.2.0")
    app.state.store = store
    app.state.executor = executor
    app.include_router(router)
    return app
