# Runbook

Milestone 1 is local only. Deployed operations (alarms, retries, approvals, teardown) are added in
Milestones 2 and 3.

## Everyday commands

```bash
python -m flowforge_schema workflows/*.yaml                         # validate specs (exit 1 if invalid)
python -m flowforge_worker workflows/security-event-summary.yaml    # run locally, prints the run record
python -m pytest                                                    # full test suite
```

## Reading a failed run

A failed run record has `status` set to `failed` or `timed_out`, and `error = {type, message, step_id}`.
The failing step carries the same error, steps before it are `succeeded`, and steps after it are
`skipped`.

## Failure outcomes (as implemented and tested in M1)

| Cause | Step status | Run status | `error.type` | Message shown | Test |
|---|---|---|---|---|---|
| Malformed or invalid spec | not run | not created | none: 422 / CLI exit 2 | every issue with its location | `test_spec_schema.py`, `test_api_contract.py` |
| Task raises an unexpected exception | `failed` | `failed` | exception class name | `unhandled error in task` (original text withheld) | `test_task_crash_fails_run_skips_rest_and_hides_exception_text` |
| Task raises `TaskError` (expected failure) | `failed` | `failed` | `TaskError` | the task's own message | `test_expected_task_error_message_is_kept` |
| Task exceeds `max_runtime_seconds` | `timed_out` | `timed_out` | `StepTimeoutError` | limit that was exceeded | `test_hung_task_times_out_at_max_runtime` |
| More model calls than `max_model_calls` | `failed` | `failed` | `ModelBudgetExceededError` | limit reached | `test_model_budget_is_per_run_and_enforced` |
| Step output not a JSON object, not serialisable, or over 256 KiB | `failed` | `failed` | `TaskError` | which rule failed | `test_step_output_must_be_bounded_json` |
| Task not in the allowlist at execution (tampered spec) | `failed` | `failed` | `PolicyViolationError` | task name | `test_runner_rechecks_allowlist_on_a_tampered_spec` |
| Same `(name, version)` re-registered with different content | not run | not created | none: HTTP 409 | register a new version instead | `test_registered_version_is_immutable` |

Local timeout caveat: a hung task thread cannot be killed in-process. The run is marked
`timed_out` and the thread is left as a daemon until the process exits.
