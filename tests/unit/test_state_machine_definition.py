"""Structure of the Step Functions definition the worker code relies on."""

import json
from pathlib import Path

import pytest

ASL = Path(__file__).resolve().parents[2] / "infra/terraform/app/state_machine.asl.json"
WORKER = "arn:aws:lambda:ap-southeast-2:123456789012:function:flowforge-worker"


@pytest.fixture
def machine() -> dict:
    text = ASL.read_text(encoding="utf-8")
    assert text.count("${worker_function_arn}") == 2  # the only template variable
    return json.loads(text.replace("${worker_function_arn}", WORKER))


def test_steps_run_one_at_a_time_from_the_execution_input(machine):
    init = machine["States"][machine["StartAt"]]
    assert init["Parameters"] == {
        "run_id.$": "$.run_id",
        "step_ids.$": "$.step_ids",
        "failure": None,
    }
    steps = machine["States"][init["Next"]]
    assert steps["Type"] == "Map"
    assert steps["MaxConcurrency"] == 1
    assert steps["ItemsPath"] == "$.step_ids"
    assert steps["ItemSelector"] == {
        "action": "run_step",
        "run_id.$": "$.run_id",
        "step_id.$": "$$.Map.Item.Value",
    }
    invoke = steps["ItemProcessor"]["States"]["RunStep"]
    assert invoke["Parameters"]["FunctionName"] == WORKER
    assert "Retry" not in invoke  # retries with backoff are Milestone 3


def test_step_status_maps_to_success_or_named_failure(machine):
    states = machine["States"]["RunSteps"]["ItemProcessor"]["States"]
    choices = {c["StringEquals"]: c["Next"] for c in states["CheckStep"]["Choices"]}
    assert states[choices["succeeded"]]["Type"] == "Succeed"
    assert states[choices["timed_out"]] == {"Type": "Fail", "Error": "StepTimedOut"}
    assert states[states["CheckStep"]["Default"]] == {"Type": "Fail", "Error": "StepFailed"}


def test_every_path_finalizes_and_failed_runs_fail_the_execution(machine):
    states = machine["States"]
    run_steps = states["RunSteps"]
    assert run_steps["Next"] == "Finalize"
    assert run_steps["Catch"] == [
        {"ErrorEquals": ["States.ALL"], "ResultPath": "$.failure", "Next": "Finalize"}
    ]
    finalize = states["Finalize"]
    assert finalize["Parameters"]["Payload"] == {
        "action": "finalize",
        "run_id.$": "$.run_id",
        "failure.$": "$.failure",
    }
    outcome = states[finalize["Next"]]
    assert outcome["Choices"] == [
        {"Variable": "$.status", "StringEquals": "succeeded", "Next": "RunSucceeded"}
    ]
    assert states[outcome["Default"]]["Type"] == "Fail"  # drives the run-failure alarm
