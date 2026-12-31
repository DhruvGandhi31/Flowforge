"""Request and response models: the HTTP contract of the control API."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from jobpermit_schema import MAX_SPEC_BYTES, RegisteredWorkflow, SpecIssue, WorkflowName

__all__ = [
    "ApprovalRequest",
    "ErrorResponse",
    "RegisterWorkflowRequest",
    "RegisteredWorkflow",
    "SpecErrorDetail",
    "SpecErrorResponse",
    "SubmitRunRequest",
    "WorkflowSummary",
]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegisterWorkflowRequest(_Request):
    spec_yaml: str = Field(min_length=1, max_length=MAX_SPEC_BYTES)


class SubmitRunRequest(_Request):
    workflow: WorkflowName
    version: int = Field(ge=1, strict=True)


class ApprovalRequest(_Request):
    decision: Literal["approve", "reject"]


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
