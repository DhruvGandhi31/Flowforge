# Runbook

Deploy and teardown steps are in the README. Retries, schedules and approvals arrive in M3.

## Everyday commands

```bash
python -m flowforge_schema workflows/*.yaml                         # validate specs (exit 1 if invalid)
python -m flowforge_worker workflows/security-event-summary.yaml    # run locally, prints the run record
python -m pytest                                                    # full test suite (AWS via moto)
python scripts/build_lambda.py                                      # build/lambda.zip
python scripts/smoke_test.py --api-url <api_endpoint> [--runs N]    # deployed check (billed)
```

## Reading a failed run

A failed run record has `status` set to `failed` or `timed_out`, and `error = {type, message, step_id}`.
The failing step carries the same error, steps before it are `succeeded`, and steps after it are
`skipped`.

Deployed, to find out more about a run:
1. **Record.** `GET /runs/{run_id}`, or the `flowforge-runs` table item.
2. **Execution.** Step Functions console > `flowforge-run-executor` > execution named `<run_id>`.
3. **Logs.** CloudWatch Logs Insights over `/aws/lambda/flowforge-worker` and
   `/aws/lambda/flowforge-control-api`:
   ```
   fields @timestamp, level, message, step_id, status, error
   | filter run_id = "<run_id>" | sort @timestamp asc
   ```
4. **Artefacts.** `s3://flowforge-artefacts-<account>-ap-southeast-2/runs/<run_id>/steps/<step_id>.json`.
   They expire after 30 days.

## When the `flowforge-run-failures` alarm fires

1. List recent failed runs: `GET /runs?limit=20`, then look at `status` and `error`.
2. If `error.type` is a task error (`TaskError`, `StepTimeoutError`, `ModelBudgetExceededError`),
   the workflow or its data is at fault. Fix it and register a **new version**.
3. If it's `Lambda.*`, `States.*`, `StepIncomplete` or `StartExecutionFailed`, the platform is at
   fault. Check the worker's logs for that `run_id` and its throttles and errors. There are no
   automatic retries yet.
4. If a run stays `running` past its `deadline_at`, the execution was aborted or hit the
   state-machine timeout, so Finalize never ran. Close it by invoking the worker with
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
| *Deployed:* the worker crashes or Lambda times out mid-step | `failed` | `failed` | the Step Functions error name, e.g. `Lambda.Unknown` | step did not report a result | `test_finalize_marks_a_step_that_never_reported_as_failed` |
| *Deployed:* `StartExecution` is refused | all `skipped` | `failed` | `StartExecutionFailed` | run ended before its steps completed | `test_failed_start_closes_the_run_instead_of_leaving_it_pending` |
| *Deployed:* duplicate delivery of a finished step | unchanged | unchanged | none | the stored result is returned without re-running | `test_duplicate_delivery_of_a_finished_step_does_not_rerun` |
| *Deployed:* duplicate delivery while the step runs | unchanged | then as above | `DuplicateDeliveryError` (worker error) | none | `test_duplicate_delivery_while_running_is_refused` |

Timeout caveat: a hung task thread can't be killed in-process. The step is recorded `timed_out`,
and the thread lingers until the process (or Lambda environment) is recycled.
