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

## What exists after Milestone 1

| Component | Package | Local (M1) | Deployed (from M2) |
|---|---|---|---|
| Spec schema and validator | `flowforge_schema` | same code | same code, used by the API Lambda and CI |
| Run record models | `flowforge_schema.runs` | same | persisted in DynamoDB |
| Workflow registry | `flowforge_api.store.InMemoryStore` | dict + lock, conditional insert | DynamoDB, `attribute_not_exists` conditional put |
| Orchestration | `flowforge_worker.runner` | in-process, dependency order | Step Functions Standard state machine |
| Tasks | `flowforge_worker.tasks` | called in-process | same functions behind task Lambda handlers |
| Model access | `flowforge_worker.model` | offline stub | bounded real model client (M4) |
| Step outputs | inline in the run record | inline | S3 artefacts, keys in the run record |

Package dependencies: `control-api -> worker -> workflow-schema`. The API depends on the worker only
for the M1 local executor (`create_app(executor=...)`), which Milestone 2 replaces with a Step
Functions start call.

## Key design choices

- **The task catalogue is the allowlist.** `flowforge_schema.tasks.TASK_CATALOGUE` lists every
  approved task type with its params model and two flags: `uses_model` and `consumes_input`. A spec
  can only name catalogue tasks, and each step's params must validate against that task's model.
- **Validation is total, and errors are collected.** A `WorkflowSpec` object only exists if every
  rule passed. Cross-field rules run as one model validator that reports all problems at once, each
  with a location (`steps.1.depends_on`).
- **Immutable versions by content hash.** `digest()` is SHA-256 over the canonical JSON form, so
  comments and YAML layout don't change it. Registering an existing `(name, version)` with the same
  digest returns 200; a different digest returns 409. Each run records the `spec_digest` it executed.
- **The runner doesn't trust the validator.** At execution it re-checks the allowlist, re-validates
  params, meters model calls per run, enforces the wall-clock limit, and bounds step outputs to
  256 KiB of JSON (the Step Functions payload limit).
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
- `params` validate against the task's params model. Fixture names are bare identifiers, so
  there is no path traversal.

YAML loading: `SafeLoader` plus duplicate-key rejection, alias rejection, a 64 KiB cap, and a
mapping root.

## Run lifecycle

`pending -> running -> succeeded | failed | timed_out` (step states add `skipped`). In M1 runs go
straight to a terminal state inside the request; `pending` and `running` are part of the contract
for the deployed path.
