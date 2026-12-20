"""Security tests for the local core: hostile spec input and tampered specs at run time."""

import time

import pytest

from flowforge_schema import (
    MAX_SPEC_BYTES,
    ReadFixtureParams,
    RunStatus,
    SpecValidationError,
    Step,
    parse_spec,
)
from flowforge_worker.model import ModelBudget, offline_model
from flowforge_worker.runner import run_workflow
from flowforge_worker.tasks import BUILTIN_TASKS, TaskContext, TaskError, read_fixture


def _root_issue(text: str) -> str:
    with pytest.raises(SpecValidationError) as info:
        parse_spec(text)
    return info.value.issues[0].msg


def test_duplicate_key_cannot_widen_the_allowlist(example_yaml):
    # A second allowed_tasks later in the mapping would silently win with yaml.safe_load.
    hostile = example_yaml.replace(
        "  max_runtime_seconds: 180\n",
        "  max_runtime_seconds: 180\n  allowed_tasks: [read_fixture, summarise_events, "
        "data_quality_report]\n",
    )
    assert "duplicate key 'allowed_tasks'" in _root_issue(hostile)


def test_alias_expansion_bomb_is_rejected_quickly():
    bomb = "a: &a [x, x, x, x, x, x, x, x, x]\n" + "".join(
        f"{chr(98 + i)}: &{chr(98 + i)} [*{chr(97 + i)}, *{chr(97 + i)}, *{chr(97 + i)}]\n"
        for i in range(8)
    )
    start = time.monotonic()
    assert "aliases are not allowed" in _root_issue(bomb)
    assert time.monotonic() - start < 1


@pytest.mark.parametrize(
    "payload",
    [
        "!!python/object/apply:os.system ['echo pwned']",
        "name: !!python/name:os.system\n",
        "name: !custom x\n",
    ],
)
def test_non_plain_yaml_tags_are_rejected(payload):
    assert "could not determine a constructor" in _root_issue(payload)


def test_oversized_spec_is_rejected():
    assert f"exceeds {MAX_SPEC_BYTES} bytes" in _root_issue("#" * (MAX_SPEC_BYTES + 1))


@pytest.mark.parametrize("text", ["- a\n- b\n", "just a string\n", "42\n", ""])
def test_spec_root_must_be_a_mapping(text):
    assert _root_issue(text) == "spec must be a YAML mapping"


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("name: security-event-summary", "name: no"),  # YAML 1.1 boolean
        ("trigger: manual", "trigger: on"),  # YAML 1.1 boolean
        ("version: 1", "version: 1.0"),  # float, not int
    ],
)
def test_yaml_type_coercions_are_not_accepted(example_yaml, original, replacement):
    with pytest.raises(SpecValidationError):
        parse_spec(example_yaml.replace(original, replacement))


@pytest.mark.parametrize(
    "name", ["../secrets", "..\\secrets", "/etc/passwd", "C:/Windows/win", "events.json", "Events"]
)
def test_fixture_path_traversal_rejected_by_schema(base_spec, to_yaml, name):
    base_spec["steps"][0]["params"] = {"fixture": name}
    with pytest.raises(SpecValidationError) as info:
        parse_spec(to_yaml(base_spec))
    assert [i.loc for i in info.value.issues] == ["steps.0.params.fixture"]


def test_fixture_allowlist_holds_even_if_params_bypass_validation():
    forged = ReadFixtureParams.model_construct(fixture="../../pyproject")
    ctx = TaskContext(
        run_id="r",
        step=Step(id="collect", task="read_fixture"),
        params=forged,
        inputs={},
        budget=ModelBudget(0, offline_model),
    )
    with pytest.raises(TaskError, match="unknown fixture"):
        read_fixture(ctx)


def test_runner_rechecks_allowlist_on_a_tampered_spec(example_yaml):
    spec = parse_spec(example_yaml)
    tampered = spec.model_copy(
        update={"policy": spec.policy.model_copy(update={"allowed_tasks": ["summarise_events"]})}
    )
    called = []
    tasks = {**BUILTIN_TASKS, "read_fixture": lambda ctx: called.append(ctx) or {"records": []}}
    record = run_workflow(tampered, tasks=tasks)
    assert record.status is RunStatus.FAILED
    assert record.error is not None
    assert record.error.type == "PolicyViolationError"
    assert called == []


def test_runner_revalidates_params_on_a_tampered_spec(example_yaml):
    spec = parse_spec(example_yaml)
    bad_step = spec.steps[0].model_copy(update={"params": {"fixture": "../../etc/passwd"}})
    tampered = spec.model_copy(update={"steps": [bad_step, spec.steps[1]]})
    called = []
    tasks = {**BUILTIN_TASKS, "read_fixture": lambda ctx: called.append(ctx) or {"records": []}}
    record = run_workflow(tampered, tasks=tasks)
    assert record.status is RunStatus.FAILED
    assert called == []
