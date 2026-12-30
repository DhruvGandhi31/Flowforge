"""Catalogue of approved built-in task types and their parameter schemas.

The catalogue is the allowlist. A workflow can only name task types listed here, and each step's
``params`` must validate against that task's params model (unknown keys are rejected).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Final, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

TaskName = Literal["read_fixture", "summarise_events", "data_quality_report", "publish_report"]

# Fixture names are bare identifiers: no dots, slashes or drive letters, so no path traversal.
FixtureName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
FieldName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")]


class TaskParams(BaseModel):
    """Base for every task's params: strict types, no unknown keys, immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ReadFixtureParams(TaskParams):
    fixture: FixtureName = "security_events"


class SummariseEventsParams(TaskParams):
    pass


class DataQualityParams(TaskParams):
    required_fields: list[FieldName] = Field(default_factory=list, max_length=20)


class PublishReportParams(TaskParams):
    pass


@dataclass(frozen=True)
class TaskType:
    params_model: type[TaskParams]
    uses_model: bool  # calls a language model, so needs policy.max_model_calls >= 1
    consumes_input: bool  # reads upstream step outputs, so needs depends_on
    side_effect: bool = False  # acts outside the run: a human must approve the step first


_CATALOGUE: dict[TaskName, TaskType] = {
    "read_fixture": TaskType(ReadFixtureParams, uses_model=False, consumes_input=False),
    "summarise_events": TaskType(SummariseEventsParams, uses_model=True, consumes_input=True),
    "data_quality_report": TaskType(DataQualityParams, uses_model=False, consumes_input=True),
    "publish_report": TaskType(
        PublishReportParams, uses_model=False, consumes_input=True, side_effect=True
    ),
}
TASK_CATALOGUE: Final[Mapping[TaskName, TaskType]] = MappingProxyType(_CATALOGUE)

TASK_NAMES: Final[tuple[TaskName, ...]] = get_args(TaskName)
