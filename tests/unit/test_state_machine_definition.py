"""Structure of the Step Functions definition the worker code relies on."""

import json
from pathlib import Path

import pytest

from flowforge_worker.handler import MAX_RETRIES

ASL = Path(__file__).resolve().parents[2] / "infra/terraform/app/state_machine.asl.json"
WORKER = "arn:aws:lambda:ap-southeast-2:123456789012:function:flowforge-worker"


@pytest.fixture
def machine() -> dict:
    text = ASL.read_text(encoding="utf-8")
    assert text.count("${worker_function_arn}") == 3  # the only template variable
    return json.loads(text.replace("${worker_function_arn}", WORKER))


def test_steps_run_one_at_a_time_from_the_execution_input(machine):
    init = machine["States"][machine["StartAt"]]
    assert init["Parameters"] == {
        "run_id.$": "$.run_id",
        "steps.$": "$.steps",
        "failure": None,
    }
    steps = machine["States"][init["Next"]]
    assert steps["Type"] == "Map"
    assert steps["MaxConcurrency"] == 1
    assert steps["ItemsPath"] == "$.steps"
    assert steps["ItemSelector"] == {
        "run_id.$": "$.run_id",
        "step_id.$": "$$.Map.Item.Value.step_id",
        "needs_approval.$": "$$.Map.Item.Value.needs_approval",
    }
    invoke = steps["ItemProcessor"]["States"]["RunStep"]
    assert invoke["Parameters"] == {
        "FunctionName": WORKER,
        "Payload": {
            "action": "run_step",
            "run_id.$": "$.run_id",
            "step_id.$": "$.step_id",
            "retry_count.$": "$$.State.RetryCount",
        },
    }


def test_transient_errors_are_retried_with_exponential_backoff(machine):
    step = machine["States"]["RunSteps"]["ItemProcessor"]["States"]["RunStep"]
    finalize = machine["States"]["Finalize"]
    for state in (step, finalize):
        (policy,) = state["Retry"]  # one policy, so RetryCount counts every retry of the state
        assert policy["MaxAttempts"] == MAX_RETRIES
        assert (policy["IntervalSeconds"], policy["BackoffRate"]) == (2, 2)
        assert policy["JitterStrategy"] == "FULL"
        assert "States.ALL" not in policy["ErrorEquals"]  # permanent errors fail at once
        assert {"Lambda.Unknown", "Lambda.TooManyRequestsException"} <= set(policy["ErrorEquals"])
    assert "TransientTaskError" in step["Retry"][0]["ErrorEquals"]


def test_side_effecting_step_waits_for_a_callback_before_it_runs(machine):
    states = machine["States"]["RunSteps"]["ItemProcessor"]["States"]
    gate = states["NeedsApproval"]
    assert gate["Choices"] == [
        {"Variable": "$.needs_approval", "BooleanEquals": True, "Next": "WaitForApproval"}
    ]
    assert gate["Default"] == "RunStep"
    wait = states["WaitForApproval"]
    assert wait["Resource"].endswith("lambda:invoke.waitForTaskToken")
    assert wait["Parameters"]["Payload"]["task_token.$"] == "$$.Task.Token"
    assert wait["Next"] == "RunStep"
    assert wait["TimeoutSeconds"] + 3600 < machine["TimeoutSeconds"]
    assert states[wait["Catch"][0]["Next"]] == {"Type": "Fail", "Error": "ApprovalTimedOut"}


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
