# Runbook

Deploy and teardown steps are in the README.

## Everyday commands

```bash
python -m jobpermit_schema workflows/*.yaml                         # validate specs (exit 1 if invalid)
python -m jobpermit_worker workflows/security-event-summary.yaml    # run locally, prints the run record
python -m pytest                                                    # full test suite (AWS via moto)
python scripts/build_lambda.py                                      # build/lambda.zip
python scripts/smoke_test.py --api-url <api_endpoint> [--runs N]    # deployed check (billed)
```

## Approving a step

1. Find the run: a step with status `awaiting_approval` in `GET /runs`. Read the outputs of the steps
   before it (their `artefact_key`) before deciding.
2. `POST /runs/{run_id}/steps/{step_id}/approval` with `{"decision": "approve"}` or `"reject"`. Your IAM ARN
   must be in `approver_arns`.
3. A 502 means the decision is stored but the run was not told. Send the same decision again.

An unanswered request fails the run after 24 hours. A rejected or expired run counts as failed, so
it also triggers the alarm.

## Schedules

- **Stop one:** register a newer version of the workflow with `trigger: manual`.
- **A scheduled run is missing:** check `/aws/lambda/jobpermit-schedule-trigger`. No alarm covers a
  schedule that never starts a run.
- **502 on registration:** the version is stored but its schedule is not. Register the same content again.

## Reading a failed run

A failed run record has `status` set to `failed` or `timed_out`, and `error = {type, message, step_id}`.
The failing step carries the same error, steps before it are `succeeded`, and steps after it are
`skipped`.

Deployed, to find out more about a run:
1. **Record.** `GET /runs/{run_id}`, or the `jobpermit-runs` table item.
2. **Execution.** Step Functions console > `jobpermit-run-executor` > execution named `<run_id>`.
3. **Logs.** CloudWatch Logs Insights over `/aws/lambda/jobpermit-worker` and
   `/aws/lambda/jobpermit-control-api`:
   ```
   fields @timestamp, level, message, step_id, status, error
   | filter run_id = "<run_id>" | sort @timestamp asc
   ```
4. **Artefacts.** `s3://jobpermit-artefacts-<account>-ap-southeast-2/runs/<run_id>/steps/<step_id>.json`.
   They expire after 30 days.

## When the `jobpermit-run-failures` alarm fires

1. List recent failed runs: `GET /runs?limit=20`, then look at `status` and `error`.
2. If `error.type` is a task error (`TaskError`, `StepTimeoutError`, `ModelBudgetExceededError`),
   the workflow or its data is at fault. Fix it and register a **new version**.
3. If it's `Lambda.*`, `States.*`, `StepIncomplete` or `StartExecutionFailed`, the platform is at
   fault. Transient errors were already retried 3 times. Check the worker's logs for that `run_id` and
   its throttles and errors.
4. `ABORTED` or `TIMED_OUT` means the execution was stopped from outside and the run was closed by
   reconciliation. If a run still stays `running` past its `deadline_at` with no step awaiting approval,
   close it by invoking the worker with
   `{"action": "finalize", "run_id": "<run_id>", "failure": {"Error": "Manual"}}`.

## Failure outcomes

These apply to both the local runner and the deployed worker unless marked otherwise.

| Cause | Step status | Run status | `error.type` | Message shown | Test |
|---|---|---|---|---|---|
| Malformed or invalid spec | not run | not created | none: 422 / CLI exit 2 | every issue with its location | `test_spec_schema.py`, `test_api_contract.py` |
| Task raises an unexpected exception | `failed` | `failed` | exception class name | `unhandled error in task` (original text withheld) | `test_task_crash_fails_run_skips_rest_and_hides_exception_text` |
| Task raises `TaskError` (expected failure) | `failed` | `failed` | `TaskError` | the task's own message | `test_expected_task_error_message_is_kept` |
| Task exceeds `max_runtime_seconds` | `timed_out` | `timed_out` | `StepTimeoutError` | limit that was exceeded | `test_hung_task_times_out_at_max_runtime` |
| More model calls than `max_model_calls` | `failed` | `failed` | `ModelBudgetExceededError` | limit reached | `test_model_budget_is_per_run_and_enforced` |
| Step output not a JSON object, not serialisable, or over 256 KiB | `failed` | `failed` | `TaskError` | which rule failed | `test_step_output_must_be_bounded_json` |
| Task not in the allowlist at execution (tampered spec) | `failed` | `failed` | `PolicyViolationError` | task name | `test_runner_rechecks_allowlist_on_a_tampered_spec` |
| Same `(name, version)` re-registered with different content | not run | not created | none: HTTP 409 | register a new version instead | `test_registered_version_is_immutable`, `test_registry_conflict_is_409_with_dynamodb` |
| *Deployed:* the run's deadline already passed when the step starts | `timed_out` | `timed_out` | `StepTimeoutError` | limit that was exceeded | `test_past_deadline_times_out_without_running` |
| *Deployed:* the step needs longer than the worker Lambda has left | `timed_out` | `timed_out` | `StepTimeoutError` | limit that was exceeded | `test_hung_task_is_cut_at_the_lambda_budget` |
| *Deployed:* the registered spec no longer matches the run's digest | `failed` | `failed` | `SpecDigestMismatch` | registered spec does not match run | `test_registry_tampering_is_detected_by_digest` |
| *Deployed:* a transient error (throttling, failed S3 call, worker crash) that clears within 3 retries | `succeeded` | `succeeded` | none | `attempts` shows the tries | `test_transient_failure_is_retried_and_the_run_succeeds` |
| *Deployed:* the worker crashes or Lambda times out on every try | `failed` | `failed` | the Step Functions error name, e.g. `Lambda.Unknown` | step did not report a result | `test_worker_that_always_crashes_ends_as_a_failed_run` |
| *Deployed:* a transient task error on every try | `failed` | `failed` | `TransientTaskError`, `ArtefactReadError` or `ArtefactWriteError` | the task's own message | `test_retries_stop_at_the_limit_and_keep_the_reason` |
| *Deployed:* the execution is aborted or hits the state machine timeout | `failed` or `skipped` | `failed` | `ABORTED` or `TIMED_OUT` | step did not report a result | `test_aborted_execution_is_reconciled` |
| *Deployed:* the approver rejects | `failed` | `failed` | `ApprovalRejected` | rejected by the approver | `test_rejected_step_never_runs` |
| *Deployed:* nobody decides within 24 h | `failed` | `failed` | `ApprovalTimedOut` | step was not approved | `test_unanswered_approval_times_out` |
| A side-effecting step is run without an approval | `failed` | `failed` | `ApprovalRequiredError` | needs approval | `test_step_does_not_run_without_an_approval_even_if_invoked` |
| Same idempotency key, same payload | unchanged | one run | none: HTTP 200 | the existing run | `test_same_key_and_payload_is_one_run` |
| Same idempotency key, different payload | not run | not created | none: HTTP 409 | key was already used | `test_same_key_with_another_payload_is_rejected` |
| *Deployed:* `StartExecution` is refused | all `skipped` | `failed` | `StartExecutionFailed` | run ended before its steps completed | `test_failed_start_closes_the_run_instead_of_leaving_it_pending` |
| *Deployed:* duplicate delivery of a finished step | unchanged | unchanged | none | the stored result is returned without re-running | `test_duplicate_delivery_of_a_finished_step_does_not_rerun` |
| *Deployed:* duplicate delivery while the step runs | unchanged | then as above | `DuplicateDeliveryError` (worker error) | none | `test_duplicate_delivery_while_running_is_refused` |

Timeout caveat: a hung task thread can't be killed in-process. The step is recorded `timed_out`,
and the thread lingers until the process (or Lambda environment) is recycled.
