# FlowForge — Guardrailed Workflow Runner (MVP)

> **Agent brief.** Read `CLAUDE.md` first (git policy, milestone protocol, working rules).
> Build milestone by milestone. Stop at the end of each one and report. Ship line = end of Milestone 4.

## Goal
Let a user register a versioned workflow (validated YAML), run it manually or on a schedule, see run
history and cost, and approve side-effecting steps, without ever handling AWS credentials. The
deliverable is the execution and governance layer, not an agent demo.

## Open decisions (ask once at the start, with these defaults)
1. Auth. Default: Cognito user pool with two groups, `operator` and `approver`.
2. Region. Default: `ap-southeast-2`.
3. Script-task packaging (Milestone 5). Default: container image run as a Lambda function.

## In scope
- Workflow spec: YAML, Pydantic-validated, immutable once versioned. Each run pins a version.
- Triggers: manual and scheduled (EventBridge Scheduler) only
- Task types: approved built-ins (fixture reader, LLM summariser, data-quality report) plus ONE
  constrained "bring your own script" type (Milestone 5)
- Policy per workflow: allowed tasks, max model calls, max runtime
- Approval gate on one external-side-effect step, using a Step Functions callback task token; verify
  approver identity and scope before resuming
- Idempotency key on run submission: same key + same payload = one run; same key + different payload =
  rejected
- Roles `operator` and `approver`, enforced server-side
- Console (React/TS): workflow list, run history, failure detail, approve button, cost per run

## Script task (the part that matches the real use case)
Analysts want to move laptop scripts onto shared infrastructure. The MVP path: the script is packaged
as a container image, run as a Lambda function inside a VPC with no internet route (S3 gateway endpoint
only), with its own minimal IAM role under a permission boundary, memory and time caps, and no secrets
except those declared in the spec.

## Out of scope (do not start)
Event-driven triggers, SQS/Fargate worker fleet, per-workflow IAM roles created at runtime (the API must
never hold IAM admin rights; use pre-created per-task-type roles), OpenTelemetry, load testing,
multi-project tenancy, a visual workflow editor.

## Architecture
API Gateway + FastAPI (Lambda) -> DynamoDB registry -> Step Functions Standard <- EventBridge Scheduler
-> task Lambdas -> S3 artefacts. Structured logs carrying workflow ID and run ID, a CloudWatch alarm on
failures, cost tags, AWS Budget alert. Terraform for all infrastructure. GitHub Actions with OIDC.
Separate deploy and runtime IAM roles.

## Example spec
```yaml
name: security-event-summary
version: 1
trigger: manual
policy:
  allowed_tasks: [read_fixture, summarise_events]
  max_model_calls: 3
  max_runtime_seconds: 180
steps:
  - id: collect
    task: read_fixture
  - id: summarise
    task: summarise_events
    depends_on: [collect]
```

## Security rules (non-negotiable)
- Treat model output as untrusted data; tool schemas and allowlists enforced in code, outside the model
- No arbitrary command execution or arbitrary outbound requests from AI tasks
- Duplicate deliveries happen (at-least-once semantics): use conditional DynamoDB writes and stable task
  IDs. Never claim exactly-once.
- Secrets only via Secrets Manager; scan for secrets in CI; never log secrets or raw sensitive inputs

## Milestones
1. **Local core.** Spec schema, validator, local runner, API contract tests.
2. **Deployed path.** Manual trigger -> Step Functions -> Lambda task -> persisted result. Terraform, OIDC
   CI, budget alert, teardown steps.
3. **Reliability.** Schedules, retries with backoff, idempotency, approval gate, failure-injection tests.
4. **AI + access + UI.** One bounded LLM task, roles, minimal console, security tests, docs.
   **<- ship line**
5. **Script task.** The constrained container path above, with tests that a bad spec is rejected.
6. *(Stretch, only if asked)* anything from "Out of scope".

## Acceptance (targets, not results; record actuals in `docs/benchmark.md` with command and date)
- 50 mock runs reconcile to terminal states
- Duplicate submission with the same idempotency key = one logical run
- Failure injection (task timeout, malformed spec, task crash) each has a documented outcome
- Negative authorisation tests all denied (operator cannot approve; cross-role access blocked)
- Injection fixture cannot make the LLM task use a tool outside the workflow allowlist
- Bad script spec (wildcard IAM request, undeclared secret) rejected
- Report observed cost per run

## Repo layout
`services/{control-api,worker}/` `packages/workflow-schema/` `web/` `workflows/` `infra/terraform/`
`tests/{unit,integration,security}/` `docs/{architecture,threat-model,runbook,benchmark}.md`
`.github/workflows/` `README.md`

---
*For the human, not the agent (ignore this section). Estimate: ~10-12 focused days. Resume wording, only
after building and with real numbers: "Built an AWS workflow platform (Step Functions, Lambda, DynamoDB,
Terraform) with versioned specs, idempotent submission, approval gates and role-based access"; "Enforced
policy-controlled LLM tool use and sandboxed script execution; validated with failure-injection and
negative security tests".*
