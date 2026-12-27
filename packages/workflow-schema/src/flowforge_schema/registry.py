"""Registry record: one stored, immutable workflow version."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from flowforge_schema.spec import WorkflowSpec


class RegisteredWorkflow(BaseModel):
    name: str
    version: int
    digest: str
    trigger_type: Literal["manual", "schedule"]
    registered_at: datetime
    spec: WorkflowSpec
    spec_yaml: str
