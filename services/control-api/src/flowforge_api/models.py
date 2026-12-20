"""Request and response models: the HTTP contract of the control API."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from flowforge_schema import MAX_SPEC_BYTES, SpecIssue, WorkflowName, WorkflowSpec


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegisterWorkflowRequest(_Request):
    spec_yaml: str = Field(min_length=1, max_length=MAX_SPEC_BYTES)


class SubmitRunRequest(_Request):
    workflow: WorkflowName
    version: int = Field(ge=1, strict=True)


class RegisteredWorkflow(BaseModel):
    """A stored, immutable workflow version."""

    name: str
    version: int
    digest: str
    trigger_type: Literal["manual", "schedule"]
    registered_at: datetime
    spec: WorkflowSpec
    spec_yaml: str


class WorkflowSummary(BaseModel):
    name: str
    version: int
    digest: str
    trigger_type: Literal["manual", "schedule"]
    registered_at: datetime


class ErrorResponse(BaseModel):
    detail: str


class SpecErrorDetail(BaseModel):
    message: str
    issues: list[SpecIssue]


class SpecErrorResponse(BaseModel):
    detail: SpecErrorDetail
