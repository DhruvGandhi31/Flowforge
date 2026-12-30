"""Spec schema and validator: structural rules, semantic rules, ordering, digest."""

from typing import Any

import pytest
import yaml

from flowforge_schema import (
    TASK_CATALOGUE,
    TASK_NAMES,
    ScheduleTrigger,
    SpecValidationError,
    WorkflowSpec,
    parse_spec,
)
from flowforge_schema.__main__ import main as validate_cli


def _parse(data: dict[str, Any]) -> WorkflowSpec:
    return parse_spec(yaml.safe_dump(data, sort_keys=False))


def _issues(data: dict[str, Any]) -> list[tuple[str, str]]:
    with pytest.raises(SpecValidationError) as info:
        _parse(data)
    return [(issue.loc, issue.msg) for issue in info.value.issues]


def _set(data: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    *parents, leaf = path.split(".")
    node: Any = data
    for part in parents:
        node = node[int(part)] if part.isdigit() else node[part]
    node[int(leaf) if leaf.isdigit() else leaf] = value
    return data


def test_example_spec_parses(example_yaml):
    spec = parse_spec(example_yaml)
    assert spec.name == "security-event-summary"
    assert spec.version == 1
    assert spec.trigger == "manual"
    assert spec.trigger_type == "manual"
    assert [s.id for s in spec.execution_order()] == ["collect", "summarise"]


def test_repo_workflows_are_valid_and_named_after_their_file(workflows_dir):
    files = sorted(workflows_dir.glob("*.yaml"))
    assert files, "expected example workflows in workflows/"
    for path in files:
        spec = parse_spec(path.read_text(encoding="utf-8"))
        assert spec.name == path.stem


def test_catalogue_covers_every_task_name():
    assert set(TASK_CATALOGUE) == set(TASK_NAMES)


@pytest.mark.parametrize(
    "expression", ["rate(5 minutes)", "rate(1 hour)", "rate(1 day)", "cron(0 9 * * ? *)"]
)
def test_schedule_trigger_accepts_rate_and_cron(base_spec, expression):
    spec = _parse(_set(base_spec, "trigger", {"schedule": expression}))
    assert spec.trigger == ScheduleTrigger(schedule=expression)
    assert spec.trigger_type == "schedule"


@pytest.mark.parametrize(
    ("path", "value", "expected_loc"),
    [
        ("name", "Bad_Name", "name"),
        ("name", "x", "name"),
        ("version", 0, "version"),
        ("version", "1", "version"),
        ("version", True, "version"),
        ("version", 1.5, "version"),
        ("trigger", "on-push", "trigger"),
        ("trigger", {"schedule": "every 5 minutes"}, "trigger"),
        ("trigger", {"schedule": "rate(0 minutes)"}, "trigger"),
        ("policy.max_model_calls", 51, "policy.max_model_calls"),
        ("policy.max_model_calls", -1, "policy.max_model_calls"),
        ("policy.max_runtime_seconds", 0, "policy.max_runtime_seconds"),
        ("policy.max_runtime_seconds", 3601, "policy.max_runtime_seconds"),
        ("policy.allowed_tasks", [], "policy.allowed_tasks"),
        ("policy.allowed_tasks", ["read_fixture", "read_fixture"], "policy.allowed_tasks"),
        ("policy.allowed_tasks", ["read_fixture", "run_shell"], "policy.allowed_tasks.1"),
        ("policy.max_tokens", 100, "policy.max_tokens"),
        ("owner", "someone", "owner"),
        ("steps", [], "steps"),
        ("steps.0.id", "Collect!", "steps.0.id"),
        ("steps.0.task", "http_request", "steps.0.task"),
        ("steps.0.retries", 3, "steps.0.retries"),
    ],
)
def test_structural_rules_reject(base_spec, path, value, expected_loc):
    issues = _issues(_set(base_spec, path, value))
    assert any(loc.startswith(expected_loc) for loc, _ in issues), issues


def test_step_count_is_capped(base_spec):
    steps = [{"id": "s0", "task": "read_fixture"}]
    steps += [
        {"id": f"s{i}", "task": "summarise_events", "depends_on": [f"s{i - 1}"]}
        for i in range(1, 21)
    ]
    assert ("steps", "List should have at most 20 items after validation, not 21") in _issues(
        _set(base_spec, "steps", steps)
    )


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        (
            [{"id": "collect", "task": "read_fixture"}, {"id": "collect", "task": "read_fixture"}],
            ("steps.1.id", "duplicate step id 'collect'"),
        ),
        (
            [{"id": "s", "task": "summarise_events", "depends_on": ["missing"]}],
            ("steps.0.depends_on", "unknown step 'missing'"),
        ),
        (
            [
                {"id": "c", "task": "read_fixture"},
                {"id": "s", "task": "summarise_events", "depends_on": ["s"]},
            ],
            ("steps.1.depends_on", "step 's' depends on itself"),
        ),
        (
            [
                {"id": "c", "task": "read_fixture"},
                {"id": "s", "task": "summarise_events", "depends_on": ["c", "c"]},
            ],
            ("steps.1.depends_on", "depends_on contains duplicates"),
        ),
        (
            [
                {"id": "a", "task": "read_fixture", "depends_on": ["b"]},
                {"id": "b", "task": "summarise_events", "depends_on": ["a"]},
            ],
            ("steps", "dependency graph has a cycle"),
        ),
        (
            [{"id": "s", "task": "summarise_events"}],
            ("steps.0.depends_on", "task 'summarise_events' needs an upstream step"),
        ),
    ],
)
def test_step_graph_rules_reject(base_spec, steps, expected):
    assert expected in _issues(_set(base_spec, "steps", steps))


def test_task_outside_allowlist_rejected(base_spec):
    base_spec["steps"].append(
        {"id": "dq", "task": "data_quality_report", "depends_on": ["collect"]}
    )
    assert (
        "steps.2.task",
        "task 'data_quality_report' is not in policy.allowed_tasks",
    ) in _issues(base_spec)


def test_model_task_needs_model_budget(base_spec):
    issues = _issues(_set(base_spec, "policy.max_model_calls", 0))
    assert (
        "policy.max_model_calls",
        "step 'summarise' calls a model but the budget is 0",
    ) in issues


@pytest.mark.parametrize(
    ("params", "expected_loc"),
    [
        ({"path": "/etc/passwd"}, "steps.0.params.path"),
        ({"fixture": 7}, "steps.0.params.fixture"),
        ({"fixture": "Security Events"}, "steps.0.params.fixture"),
    ],
)
def test_step_params_validated_against_task_schema(base_spec, params, expected_loc):
    issues = _issues(_set(base_spec, "steps.0.params", params))
    assert any(loc == expected_loc for loc, _ in issues), issues


def test_all_semantic_problems_reported_together(base_spec):
    base_spec["policy"]["max_model_calls"] = 0
    base_spec["steps"][0]["params"] = {"unexpected": True}
    base_spec["steps"][1]["depends_on"] = ["nowhere"]
    locs = {loc for loc, _ in _issues(base_spec)}
    assert {"policy.max_model_calls", "steps.0.params.unexpected", "steps.1.depends_on"} <= locs


def test_execution_order_is_topological_with_stable_ties(base_spec):
    base_spec["policy"]["allowed_tasks"] = ["read_fixture", "data_quality_report"]
    base_spec["policy"]["max_model_calls"] = 0
    base_spec["steps"] = [
        {"id": "d", "task": "data_quality_report", "depends_on": ["c", "b"]},
        {"id": "c", "task": "data_quality_report", "depends_on": ["a"]},
        {"id": "b", "task": "data_quality_report", "depends_on": ["a"]},
        {"id": "a", "task": "read_fixture"},
    ]
    assert [s.id for s in _parse(base_spec).execution_order()] == ["a", "c", "b", "d"]


def test_digest_ignores_layout_and_comments_but_not_content(example_yaml, base_spec):
    reformatted = (
        "# a comment\nversion: 1\nname: security-event-summary\ntrigger: manual\n"
        "policy: {max_runtime_seconds: 180, max_model_calls: 3, "
        "allowed_tasks: [read_fixture, summarise_events]}\n"
        "steps:\n- {id: collect, task: read_fixture, depends_on: [], params: {}}\n"
        "- {id: summarise, task: summarise_events, depends_on: [collect]}\n"
    )
    assert parse_spec(reformatted).digest() == parse_spec(example_yaml).digest()
    changed = _parse(_set(base_spec, "policy.max_model_calls", 2))
    assert changed.digest() != parse_spec(example_yaml).digest()
    assert changed.digest().startswith("sha256:")


def test_validate_cli_exit_codes(workflows_dir, tmp_path, capsys):
    good = sorted(str(p) for p in workflows_dir.glob("*.yaml"))
    assert validate_cli(good) == 0
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: x\n", encoding="utf-8")
    assert validate_cli([*good, str(bad)]) == 1
    assert "INVALID" in capsys.readouterr().err


def test_only_one_side_effecting_step_is_allowed(workflows_dir):
    text = (workflows_dir / "approved-quality-report.yaml").read_text(encoding="utf-8")
    assert parse_spec(text).steps[-1].task == "publish_report"
    second = "  - {id: again, task: publish_report, depends_on: [quality]}\n"
    with pytest.raises(SpecValidationError) as exc:
        parse_spec(text + second)
    assert [(i.loc, i.msg) for i in exc.value.issues] == [
        ("steps.3.task", "only one side-effecting step is allowed")
    ]
