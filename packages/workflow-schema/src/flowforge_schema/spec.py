"""Workflow spec model.

Structural rules are field types and constraints. Cross-field rules (step graph, allowlist, task
params) live in ``semantic_problems`` and run as a model validator, so a ``WorkflowSpec`` that
exists has passed every check. All problems are collected and reported together.
"""

import hashlib
import json
from collections.abc import Sequence
from typing import Annotated, Any, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from flowforge_schema.tasks import TASK_CATALOGUE, TaskName

# Platform ceilings: a workflow's policy can be tighter, never looser.
MAX_STEPS: Final = 20
MAX_MODEL_CALLS: Final = 50
MAX_RUNTIME_SECONDS: Final = 3600

NAME_PATTERN: Final = r"^[a-z][a-z0-9-]{1,62}$"
WorkflowName = Annotated[str, StringConstraints(pattern=NAME_PATTERN)]
StepId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
# EventBridge Scheduler rate() or cron() expression; the service does the full parse at deploy.
_RATE = r"rate\([1-9][0-9]{0,3} (minute|minutes|hour|hours|day|days)\)"
_CRON = r"cron\([^()]{1,100}\)"
ScheduleExpression = Annotated[str, StringConstraints(pattern=rf"^({_RATE}|{_CRON})$")]

Problem = tuple[str, str]  # (location, message)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ScheduleTrigger(_StrictModel):
    schedule: ScheduleExpression


class Policy(_StrictModel):
    allowed_tasks: list[TaskName] = Field(min_length=1)
    max_model_calls: int = Field(ge=0, le=MAX_MODEL_CALLS)
    max_runtime_seconds: int = Field(ge=1, le=MAX_RUNTIME_SECONDS)

    @field_validator("allowed_tasks")
    @classmethod
    def _no_duplicates(cls, value: list[TaskName]) -> list[TaskName]:
        if len(set(value)) != len(value):
            raise ValueError("allowed_tasks contains duplicates")
        return value


class Step(_StrictModel):
    id: StepId
    task: TaskName
    depends_on: list[StepId] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)


class WorkflowSpec(_StrictModel):
    name: WorkflowName
    version: int = Field(ge=1)
    trigger: Literal["manual"] | ScheduleTrigger
    policy: Policy
    steps: list[Step] = Field(min_length=1, max_length=MAX_STEPS)

    @model_validator(mode="after")
    def _check_semantics(self) -> Self:
        problems = semantic_problems(self)
        if problems:
            raise PydanticCustomError(
                "workflow_semantics",
                "workflow has {count} semantic problem(s)",
                {"count": len(problems), "problems": problems},
            )
        return self

    def execution_order(self) -> list[Step]:
        """Steps in dependency order; ties keep the order written in the spec."""
        order = topological_order(self.steps)
        if order is None:  # unreachable for a validated spec
            raise ValueError("step graph has a cycle")
        by_id = {step.id: step for step in self.steps}
        return [by_id[step_id] for step_id in order]

    def digest(self) -> str:
        """Content hash of the canonical form; comments and YAML layout do not affect it."""
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @property
    def trigger_type(self) -> Literal["manual", "schedule"]:
        return "manual" if self.trigger == "manual" else "schedule"


def topological_order(steps: Sequence[Step]) -> list[str] | None:
    """Kahn's algorithm with a stable tie-break. Returns None if the graph has a cycle."""
    pending = {step.id: set(step.depends_on) for step in steps}
    order: list[str] = []
    while pending:
        ready = next((sid for sid, deps in pending.items() if not deps), None)
        if ready is None:
            return None
        order.append(ready)
        del pending[ready]
        for deps in pending.values():
            deps.discard(ready)
    return order


def semantic_problems(spec: WorkflowSpec) -> list[Problem]:
    problems: list[Problem] = []
    problems += _step_id_problems(spec.steps)
    problems += _dependency_problems(spec.steps)
    problems += _approval_problems(spec.steps)
    for index, step in enumerate(spec.steps):
        problems += _task_problems(spec.policy, index, step)
    if not problems and topological_order(spec.steps) is None:
        problems.append(("steps", "dependency graph has a cycle"))
    return problems


def _step_id_problems(steps: Sequence[Step]) -> list[Problem]:
    seen: set[str] = set()
    problems: list[Problem] = []
    for index, step in enumerate(steps):
        if step.id in seen:
            problems.append((f"steps.{index}.id", f"duplicate step id '{step.id}'"))
        seen.add(step.id)
    return problems


def _dependency_problems(steps: Sequence[Step]) -> list[Problem]:
    known = {step.id for step in steps}
    problems: list[Problem] = []
    for index, step in enumerate(steps):
        loc = f"steps.{index}.depends_on"
        if len(set(step.depends_on)) != len(step.depends_on):
            problems.append((loc, "depends_on contains duplicates"))
        for dep in step.depends_on:
            if dep == step.id:
                problems.append((loc, f"step '{step.id}' depends on itself"))
            elif dep not in known:
                problems.append((loc, f"unknown step '{dep}'"))
    return problems


def _approval_problems(steps: Sequence[Step]) -> list[Problem]:
    """One approval gate per run, so one approval can never cover a second side effect."""
    gated = [i for i, step in enumerate(steps) if TASK_CATALOGUE[step.task].side_effect]
    return [(f"steps.{i}.task", "only one side-effecting step is allowed") for i in gated[1:]]


def _task_problems(policy: Policy, index: int, step: Step) -> list[Problem]:
    loc = f"steps.{index}"
    task_type = TASK_CATALOGUE[step.task]
    problems: list[Problem] = []
    if step.task not in policy.allowed_tasks:
        problems.append((f"{loc}.task", f"task '{step.task}' is not in policy.allowed_tasks"))
    if task_type.uses_model and policy.max_model_calls < 1:
        problems.append(
            ("policy.max_model_calls", f"step '{step.id}' calls a model but the budget is 0")
        )
    if task_type.consumes_input and not step.depends_on:
        problems.append((f"{loc}.depends_on", f"task '{step.task}' needs an upstream step"))
    try:
        task_type.params_model.model_validate(step.params)
    except ValidationError as exc:
        for err in exc.errors(include_url=False, include_input=False):
            field = ".".join(str(part) for part in err["loc"])
            problems.append((f"{loc}.params.{field}".rstrip("."), err["msg"]))
    return problems
