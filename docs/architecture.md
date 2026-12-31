# Architecture

## Target (from the spec)

```
API Gateway + FastAPI (Lambda) -> DynamoDB registry -> Step Functions Standard <- EventBridge Scheduler
                                                              |
                                                       task Lambdas -> S3 artefacts
```

Plus structured logs carrying workflow ID and run ID, a CloudWatch alarm on failures, cost tags, an
AWS Budget alert, Terraform for all infrastructure, GitHub Actions with OIDC, and separate deploy and
runtime IAM roles.

## What exists after Milestone 3

```
client --SigV4--> API Gateway HTTP API --> control API Lambda (FastAPI + Mangum)
                                              | 1. put run (pending), conditional
                                              | 2. StartExecution(name = run_id)
                                              v
            DynamoDB (workflows, runs) <-- Step Functions "jobpermit-run-executor"
                     ^                        | Map over steps, MaxConcurrency 1, retries;
                     |                        | waits for an approval callback if needed
                     |                        v
                     +---------------- worker Lambda --> S3 runs/{run_id}/steps/{step_id}.json
                                              | (Catch or done) --> worker "finalize"

EventBridge Scheduler --> schedule-trigger Lambda --> same submission code as POST /runs
EventBridge rule (execution failed, timed out, aborted) --> worker "finalize"
```

| Component | Code | Local | Deployed |
|---|---|---|---|
| Spec schema, validator | `jobpermit_schema` | same | same, in both Lambdas and CI |
| Registry | `InMemoryStore` / `DynamoStore` | dict + lock | `workflows` table, insert-only conditional put |
| Run records | same stores | dict | `runs` table + GSIs `by_workflow`, `all_runs` |
| Orchestration | `runner.run_workflow` / state machine | in-process | Step Functions Standard (`state_machine.asl.json`) |
| Step execution | `runner.execute_step` | in-process | same function, inside `handler.run_step` |
| Model budget | `ModelBudget` / `DynamoBudget` | counter | conditional `model_calls < limit` update |
| Step outputs | inline `output` | inline | S3 object, `artefact_key` in the record |

Package dependencies: `control-api -> worker -> workflow-schema`. The worker owns the DynamoDB and S3
code because every Lambda needs it; the API adds the `Store` protocol, the in-memory store and the
executors (`LocalExecutor`, `StepFunctionsExecutor`). All three functions ship from one zip built by
`scripts/build_lambda.py` (python3.12, arm64; boto3 comes from the runtime).

## Deployed run lifecycle

1. **API.** `POST /runs` writes the run record with status `pending`, every step `pending` and a
   `deadline_at`. The write is conditional on `attribute_not_exists(run_id)`. The API then calls
   `StartExecution` with `name = run_id`; execution names are unique, so a run cannot start twice.
   If the start fails, the API closes the run as `failed` (`StartExecutionFailed`) instead of
   leaving it pending.
2. **State machine.** It iterates the steps one at a time (`Map`, `MaxConcurrency: 1`). For each
   step the worker:
   - loads the run and the registered spec, refusing to run if the spec digest differs from the
     run's `spec_digest`;
   - claims the step (`pending -> running`, conditional);
   - reads upstream outputs from S3 and runs `execute_step` with the run's deadline, capped by
     the Lambda's remaining time;
   - writes the output to S3 and records the result (`running -> terminal`, conditional).
3. **Step outcome.** A non-succeeded step makes the iteration end in a `Fail` state (`StepFailed` or
   `StepTimedOut`). That stops the Map, and `Catch` passes the error name to `Finalize`.
4. **Finalize.** It derives the terminal status from the step records. A `pending` step becomes
   `skipped`. A `running` step never reported back (worker crash, Lambda timeout) and becomes
   `failed` with the orchestrator's error name; the error `Cause` is never stored. The write is
   conditional on the run still being open, so a finished run is never reopened. If the run is
   not `succeeded`, the execution ends in `Fail`, which feeds the run-failure alarm.

**Duplicates.** Delivery is at-least-once. A duplicate delivery of a finished step returns the
stored result without re-running it, and a duplicate of a running step is refused. Nothing here
claims exactly-once.

## Reliability (Milestone 3)

- **Idempotent submission.** With an `Idempotency-Key` header, the run id is a UUIDv5 of the trigger
  type, the caller and the key. The insert-only `create_run` is therefore the deduplication, with no
  extra table. A repeat returns the stored run (200), or 409 if the payload differs. If the first
  request died before starting the execution, the repeat starts it.
- **Retries.** Step Functions retries transient Lambda errors and `TransientTaskError` (failed S3 calls)
  up to 3 times: 2 s base, doubling, full jitter. Permanent errors such as `TaskError` fail at once.
  Each try has an attempt number. A higher attempt may take over a `running` step, and `finish_step`
  only accepts the attempt that holds the step. The local runner does not retry.
- **Approval gate.** `side_effect` in the task catalogue marks a step as gated; a spec cannot opt out.
  1. The state machine calls the worker with a callback token (`waitForTaskToken`, up to 24 h). The step
     becomes `awaiting_approval`. The token is stored outside the run record, so the API never returns it.
  2. An allowlisted identity posts a decision. The API records it once, conditionally, then sends the
     callback. If the callback fails, repeating the same decision resends it.
  3. The worker runs the step only if the run record holds an approval. The run's deadline is
     extended by the time spent waiting.
- **Schedules.** Registering a version syncs one EventBridge schedule per workflow name to the latest
  version. The schedule calls a trigger Lambda, whose idempotency key is the scheduled time.
- **Reconciliation.** Aborted and timed-out executions never reach `Finalize`, so an EventBridge rule
  invokes the same finalize action. It is a no-op for a run that is already terminal.

## AWS layout, IAM and observability

- **Two Terraform stacks.**
  - `bootstrap` (local state, you apply it once) holds what the app must not be able to change:
    the state bucket, the `jobpermit-runtime-boundary` permission boundary, the GitHub OIDC deploy
    role and the budget alert.
  - `app` (S3 backend with lockfile) holds the runtime resources.
- **Deploy role vs runtime roles.**
  - The CI deploy role trusts only `repo:<owner>/<repo>:environment:dev`.
  - It can create IAM roles only named `jobpermit-runtime-*`, and only with the boundary attached;
    it cannot remove or change a boundary.
  - It has control-plane-only access to the tables and the artefact bucket: it cannot read runs
    or artefacts.
  - The runtime roles are one per component (`control-api`, `worker`, `step-functions`,
    `schedule-trigger`, `scheduler`), each least privilege. None can create or change IAM resources. The
    API's only IAM action is passing the pre-created `scheduler` role to EventBridge Scheduler.
- **Logs.**
  - Lambda JSON log format: the `extra=` fields `run_id`, `workflow`, `workflow_version`,
    `step_id`, `status` and `error` become JSON keys.
  - Step Functions logs at `ERROR` with `include_execution_data = false`, so no run inputs or
    outputs are logged.
  - API Gateway writes access logs without bodies.
  - All log groups keep 14 days.
- **Alarm.** `jobpermit-run-failures` fires on the sum of `ExecutionsFailed`, `ExecutionsTimedOut`
  and `ExecutionsAborted` (5 minutes, >= 1) and notifies an SNS email topic.
- **Cost guards.** On-demand tables; API throttling of 5 requests/s (burst 10); a 30-day lifecycle on
  artefacts; 14-day logs; a budget alert at 50% and 80% actual, and 100% forecast. All resources
  are tagged `Project`, `Environment`, `ManagedBy` and `Stack`.

## Key design choices

- **The task catalogue is the allowlist.** `jobpermit_schema.tasks.TASK_CATALOGUE` lists every
  approved task type with its params model and three flags: `uses_model`, `consumes_input` and `side_effect`. A spec
  can only name catalogue tasks, and each step's params must validate against that task's model.
- **Validation is total, and errors are collected.** A `WorkflowSpec` object only exists if every
  rule passed. Cross-field rules run as one model validator that reports all problems at once, each
  with a location (`steps.1.depends_on`).
- **Immutable versions by content hash.** `digest()` is SHA-256 over the canonical JSON form, so
  comments and YAML layout don't change it. Registering an existing `(name, version)` with the same
  digest returns 200; a different digest returns 409. Each run records the `spec_digest` it executed.
- **The runner doesn't trust the validator.** At execution (`execute_step`, on both paths) it
  re-checks the allowlist, re-validates params, meters model calls per run, enforces the wall-clock
  limit, and bounds step outputs to 256 KiB of JSON. The deployed worker also re-validates the
  spec it loads from the registry and checks its digest.
- **Fail-fast.** After a failed or timed-out step, the remaining steps are `skipped` and the run is
  `failed` or `timed_out`. Every run ends in a terminal state.

## Validation rules

Structural rules (strict types, so YAML `on`/`no`/`"1"`/`1.0` are not coerced; unknown keys rejected):

- `name`: `^[a-z][a-z0-9-]{1,62}$`. `version`: integer of at least 1.
- `trigger`: `manual`, or `{schedule: rate(N unit) | cron(...)}`.
- `policy.allowed_tasks`: non-empty, no duplicates, catalogue names only.
  `max_model_calls` 0..50, `max_runtime_seconds` 1..3600 (platform ceilings).
- `steps`: 1..20. Step `id` `^[a-z][a-z0-9_-]{0,62}$`, `task` from the catalogue.

Semantic rules:

- Step ids are unique. `depends_on` entries exist, are not duplicates or self-references, and form no cycle.
- Every step's task is in `policy.allowed_tasks`.
- A model-calling task requires `max_model_calls >= 1`.
- An input-consuming task requires at least one `depends_on`.
- At most one step may use a side-effecting task.
- `params` validate against the task's params model. Fixture names are bare identifiers, so
  there is no path traversal.

YAML loading: `SafeLoader` plus duplicate-key rejection, alias rejection, a 64 KiB cap, and a
mapping root.

## Run states

`pending -> running -> succeeded | failed | timed_out` (step states add `skipped` and
`awaiting_approval`). Locally, a run
reaches a terminal state inside the request. Deployed, the API returns `pending`, the first step
claim moves the run to `running`, and `Finalize` writes the terminal state.
