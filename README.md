<h1 align="center">JobPermit</h1>

<p align="center">
  <strong>A guardrailed workflow runner on AWS.</strong><br>
  Teams run validated, versioned automation jobs on shared serverless infrastructure.<br>
  Limits are enforced in code, and every run is recorded.
</p>

<p align="center">
  <a href="https://github.com/DhruvGandhi31/JobPermit/actions/workflows/ci.yml"><img alt="CI status" src="https://img.shields.io/github/actions/workflow/status/DhruvGandhi31/JobPermit/ci.yml?branch=main&label=CI&logo=githubactions&logoColor=white"></a>
  <a href="pyproject.toml"><img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white"></a>
  <a href="pyproject.toml"><img alt="Types: mypy strict" src="https://img.shields.io/badge/types-mypy%20strict-2A6DB2"></a>
  <a href="pyproject.toml"><img alt="Lint: Ruff" src="https://img.shields.io/badge/lint-ruff-D7FF64?logo=ruff&logoColor=black"></a>
  <a href="infra/terraform"><img alt="Terraform 1.10 or newer" src="https://img.shields.io/badge/terraform-%E2%89%A5%201.10-844FBA?logo=terraform&logoColor=white"></a>
  <a href="#deploy-to-aws"><img alt="AWS region ap-southeast-2" src="https://img.shields.io/badge/AWS-ap--southeast--2-FF9900"></a>
</p>

<p align="center">
  <img alt="Built with Python, FastAPI, AWS, DynamoDB, Terraform and GitHub Actions" src="https://skillicons.dev/icons?i=py,fastapi,aws,dynamodb,terraform,githubactions">
</p>

<p align="center">
  <a href="#why-this-exists">Why</a> ·
  <a href="#demo">Demo</a> ·
  <a href="#what-it-guarantees">Guarantees</a> ·
  <a href="#how-a-run-works">How it works</a> ·
  <a href="#quick-start-local-no-aws-needed">Quick start</a> ·
  <a href="#control-api">API</a> ·
  <a href="#deploy-to-aws">Deploy</a> ·
  <a href="#documentation">Docs</a>
</p>

> The name comes from the industrial *permit to work*: a risky job doesn't start until it has been
> checked, authorised and recorded. JobPermit applies the same rule to automation jobs.

## Why this exists

Analysts and engineers write useful automation on their laptops, for example:
- pull a batch of security events and have an LLM summarise them;
- check a dataset for missing fields.

The scripts work, but how they run causes problems:
- they use the author's personal credentials;
- nobody has reviewed what they are allowed to do;
- there is no history of what ran, on which data, or what it cost;
- nothing stops a runaway loop, a hung call or a manipulated model prompt from burning budget or
  reaching where it shouldn't.

The two usual fixes both hurt. Give everyone AWS access, and the risk just moves to the cloud.
Send every job through a platform team, and the job waits in a queue.

JobPermit is the middle path:
1. **Describe** a job as a short YAML workflow: steps from an approved task catalogue, plus a
   policy that says which tasks it may use, how many model calls it gets and how long it may run.
2. **Register** it. JobPermit validates the workflow and freezes it as an immutable version.
3. **Run** it on AWS. The policy is enforced at every step, under least-privilege roles that
   nobody has to hand out, and every run leaves a complete record.

The point of the project is that execution and governance layer, not the tasks themselves. The
LLM step is deliberately one bounded task among several. What's being demonstrated is the control
around it.

## Demo

[`approved-quality-report.yaml`](workflows/approved-quality-report.yaml) checks a synthetic dataset,
then publishes a report. Publishing is a side effect, so it needs a permit. This is real output from
the local runner, trimmed to the fields that matter.

**Without approval**, the checks run but the publish step is refused:

```console
$ python -m jobpermit_worker workflows/approved-quality-report.yaml
"status": "failed"
  collect   succeeded
  quality   succeeded
  publish   failed     ApprovalRequiredError: task 'publish_report' has a side effect and needs approval
```

**With approval**, the same workflow finishes, and the report lists the defects planted in the data:

```console
$ python -m jobpermit_worker --approve workflows/approved-quality-report.yaml
"status": "succeeded"
  collect   succeeded
  quality   succeeded  16 records: 1 not an object, 1 duplicate id (evt-012), 1 missing severity
  publish   succeeded
```

The runner prints the full run record as JSON. On AWS, the run pauses until an approver decides
through the API.

## What it guarantees

| Guarantee | How it's enforced | Since |
|---|---|---|
| A workflow can only do what its policy allows | The task catalogue is the allowlist. It is checked at registration and checked again by the worker before every step. | M1 |
| A registered version can't change afterwards | Versions are insert-only and identified by a SHA-256 content digest. Each run pins the digest, and the worker refuses to run a step if the stored spec no longer matches it. | M1, M2 |
| Limits hold even if the spec author or the model misbehaves | Model calls are counted with a conditional DynamoDB write. Each run has a deadline. Step outputs are capped at 256 KiB. The API is throttled, and an AWS Budget sends a monthly alert. | M1, M2 |
| Model output is treated as data, never as instructions | The summary is stored as a bounded string and never parsed into actions. A test that a prompt injection can't reach a tool outside the allowlist comes in M4. | M1 (partial) |
| A duplicate submission or delivery doesn't re-run work | Repeating an `Idempotency-Key` returns the first run. Every state change is a conditional write, and each Step Functions execution is named after its run id. Delivery is at-least-once; JobPermit never claims exactly-once. | M2, M3 |
| A passing AWS error doesn't fail a run | Transient errors are retried up to 3 times with backoff. A retry takes the step over, and the earlier attempt can no longer record a result. | M3 |
| Every run that executes ends in a recorded final state | A finalize step runs after the steps whether they passed or failed. Unexpected errors are recorded by type only, never as raw exception text. If an execution is aborted or hits its own timeout, an EventBridge rule triggers the finalize step instead. | M2, M3 |
| Runtime code can't widen its own permissions | Each component has its own least-privilege role under a permission boundary. CI deploys through GitHub OIDC with no stored keys. | M2 |
| Users never handle AWS credentials | Planned: Cognito login with `operator` and `approver` roles enforced server-side. Until then the API uses IAM auth, so callers sign requests with AWS credentials. | M4 |
| Side-effecting steps wait for a human approver | The run pauses on a Step Functions callback. Only identities on the approver allowlist can decide, and the worker refuses to run the step without a recorded approval. | M3 |

## How a run works

![A caller or a schedule starts a run. Step Functions takes its steps in order. A step with a side effect waits at the approval gate until an allowlisted approver decides. The worker runs each step, records the result in DynamoDB and saves the output to S3.](docs/diagrams/run-path.png)

- **Start:** the API or the schedule's Lambda stores the run as `pending`, then starts an execution
  named after the run id. Both use the same submission code.
- **Finish:** after the last step, or the first failure, the worker writes the final run status.

Callers poll `GET /runs/{run_id}` until the run reaches `succeeded`, `failed` or `timed_out`.
[docs/architecture.md](docs/architecture.md) covers the run lifecycle, the table layout, IAM and
logging.

## Status

| Milestone | Scope | State |
|---|---|---|
| 1. Local core | Spec schema, validator, local runner, API contract tests | done |
| 2. Deployed path | Step Functions, Lambda, DynamoDB, S3, Terraform, OIDC CI, budget alert | done: deployed, smoke test passed ([results](docs/benchmark.md#milestone-2-runs)) |
| 3. Reliability | Schedules, retries with backoff, idempotency keys, approval gate, failure injection | **built and tested locally; not deployed yet** |
| 4. AI, access, UI | One bounded LLM task, Cognito roles, React console, security tests (**ship line**) | not started |
| 5. Script task | Your own script as a container-image Lambda in a VPC with no internet route | not started |

Not built yet: an offline stub stands in for the LLM until M4, and there is no console until M4.

Decisions made at project start: auth is a Cognito user pool with the groups `operator` and
`approver`; the region is `ap-southeast-2`; the M5 script task runs as a container-image Lambda.

## Quick start (local, no AWS needed)

You need Python 3.12. From the repo root:

```bash
python3.12 -m venv .venv                      # Windows: py -3.12 -m venv .venv
source .venv/bin/activate                     # Windows: .venv\Scripts\activate
python -m pip install -r requirements-dev.txt

python -m jobpermit_schema workflows/*.yaml                    # validate specs; exit 1 if any is invalid
python -m jobpermit_worker workflows/security-event-summary.yaml   # run one locally; prints the run record
```

Runner exit codes: `0` succeeded, `1` failed or timed out, `2` invalid spec.

Checks, the same ones CI runs:

```bash
python -m pytest                                             # all tests; AWS code runs against moto fakes
ruff check . && ruff format --check .                        # lint
mypy -p jobpermit_schema -p jobpermit_worker -p jobpermit_api   # types (strict)
```

The test suite never touches a real AWS account.

## Writing a workflow

```yaml
name: security-event-summary      # lowercase, digits, hyphens
version: 1                        # integer >= 1; a registered version can never change
trigger: manual                   # or: {schedule: "rate(1 hour)"} / {schedule: "cron(0 9 * * ? *)"}
policy:
  allowed_tasks: [read_fixture, summarise_events]
  max_model_calls: 3              # 0..50, per run
  max_runtime_seconds: 180        # 1..3600, per run
steps:
  - id: collect
    task: read_fixture            # params: {fixture: security_events}
  - id: summarise
    task: summarise_events        # calls the model once; needs an upstream step
    depends_on: [collect]
```

- **Built-in tasks:** `read_fixture`, `summarise_events`, `data_quality_report` (params:
  `required_fields: [...]`) and `publish_report`.
- **Approval:** `publish_report` is the one side-effecting task. It always waits for an approver,
  and a workflow can have only one such step. See `workflows/approved-quality-report.yaml`; locally,
  run it with `--approve`.
- **Schedules:** times are UTC. The schedule follows the workflow's latest registered version. To
  stop it, register a newer version with `trigger: manual`.
- **Strict schema:** unknown keys are rejected anywhere in the spec. Every validation problem is
  reported at once, each with its location.
- **Full rules:** see [docs/architecture.md](docs/architecture.md#validation-rules).

## Control API

| Method and path | Success | Errors |
|---|---|---|
| `POST /workflows` `{spec_yaml}` | 201 registered, 200 identical version already registered | 409 same version with different content, 422 invalid spec or schedule, 502 schedule not set (register it again) |
| `GET /workflows` | 200 list of versions | |
| `GET /workflows/{name}/versions/{version}` | 200 version with spec and digest | 404, 422 |
| `POST /runs` `{workflow, version}`, optional `Idempotency-Key` header | 202 run record, 200 existing run for a repeated key | 404 unknown version, 409 key used with a different payload, 422 |
| `GET /runs?workflow=&limit=` | 200 runs, newest first | 422 |
| `GET /runs/{run_id}` | 200 run record | 404 |
| `POST /runs/{run_id}/steps/{step_id}/approval` `{decision: approve\|reject}` | 200 run record | 403 not an approver, 404, 409 not awaiting approval, 502 send it again |

**Deployed:**
- `POST /runs` returns `pending`; poll `GET /runs/{run_id}`.
- Step outputs live in S3, and the run record carries each step's `artefact_key`.
- Requests must be SigV4-signed (IAM auth) until M4.

**Locally** (the `create_app()` defaults), the run finishes inside the request.

## Deploy to AWS

You need Terraform >= 1.10 and Python 3.12. The one-time bootstrap also needs AWS credentials
with admin rights. Everything deploys to `ap-southeast-2`.

1. **Bootstrap (once, from your machine).** This creates the state bucket, the CI deploy role,
   the permission boundary and the budget alert.
   ```bash
   cd infra/terraform/bootstrap
   cp terraform.tfvars.example terraform.tfvars
   ```
   In `terraform.tfvars`, set:
   - `github_repository` and `alert_email`;
   - `create_github_oidc_provider = false` if the account already has the GitHub OIDC provider.

   Then apply it:
   ```bash
   terraform init && terraform apply
   ```
   Note the outputs `state_bucket` and `deploy_role_arn`, and confirm the budget email.
2. **App stack.**
   ```bash
   python scripts/build_lambda.py                 # writes build/lambda.zip
   cd infra/terraform/app
   cp backend.hcl.example backend.hcl             # bucket = the state_bucket output
   cp terraform.tfvars.example terraform.tfvars   # alert_email, approver_arns
   terraform init -backend-config=backend.hcl && terraform apply
   ```
   Confirm the SNS subscription email for the run-failure alarm. Without `approver_arns`, nobody
   can approve a side-effecting step.
3. **Smoke test.** This creates real, billed runs.
   ```bash
   API_URL=$(terraform -chdir=infra/terraform/app output -raw api_endpoint)
   python scripts/smoke_test.py --api-url "$API_URL" --runs 3
   ```
   The script exits 1 unless every run succeeded. `scripts/reliability_check.py` goes further: it
   checks idempotency, failures, approvals, an aborted execution, a schedule and 50 runs. Some of its
   runs fail on purpose, so expect the alarm email.
4. **CI deploys (optional).**
   1. In GitHub, create the environment `dev` and give it required reviewers.
   2. Set the repository variables `AWS_REGION`, `AWS_DEPLOY_ROLE_ARN` and `TF_STATE_BUCKET`.
   3. Set the `dev` environment variables `ALERT_EMAIL` and `APPROVER_ARNS` (a JSON list).
   4. Run the **deploy** workflow manually, choosing `plan` or `apply`.

Every resource is tagged `Project=jobpermit`. To see per-project cost, activate the `Project` tag
under Billing > Cost allocation tags. This is a one-time manual step.

## Teardown

Remove the app stack first, then bootstrap. Run both yourself. Destroying the app stack also deletes
every workflow schedule, because the API creates them inside a Terraform-managed schedule group.

```bash
cd infra/terraform/app && terraform destroy         # tables, bucket (+ artefacts), Lambdas, API, schedules, alarm
cd ../bootstrap && terraform destroy                # deploy role, boundary, budget, state bucket
```

- **State bucket:** it is versioned, so bootstrap's destroy fails while old state versions remain.
  Empty it first, all versions included, in the S3 console.
- **Shared OIDC provider:** with `create_github_oidc_provider = false`, bootstrap never deletes
  the GitHub provider your other projects use.
- **Log groups:** they are managed by Terraform and are deleted with the app stack.
- **Locally:** delete `.venv/` and `build/`.

## Repository layout

```
packages/workflow-schema/   jobpermit_schema: spec model, validator, strict YAML loader, run/registry records
services/worker/            jobpermit_worker: tasks, step runner, worker Lambda, DynamoDB/S3 store
services/control-api/       jobpermit_api: FastAPI control API, executors, Lambda entry point
workflows/                  example workflow specs (validated by the test suite)
infra/terraform/bootstrap/  state bucket, CI deploy role (OIDC), permission boundary, budget alert
infra/terraform/app/        tables, bucket, Lambdas, state machine, HTTP API, schedules, event rule, alarm
scripts/                    build_lambda.py (deployment zip), smoke_test.py and reliability_check.py (deployed checks)
.github/workflows/          ci.yml (lint, types, tests, terraform, gitleaks), deploy.yml (manual, OIDC)
tests/{unit,integration,security}/
docs/                       architecture, threat model, runbook, benchmark, diagrams (HTML source + PNG)
```

## What JobPermit is not

- **Not an agent framework.** The model never chooses actions; workflows are fixed lists of
  approved steps.
- **Not a general scheduler.** It has manual and scheduled triggers only, with no event-driven
  triggers and no worker fleet.
- **Not multi-tenant.** It serves one project, with no visual editor, and it never creates IAM
  roles at runtime.

## Documentation

- [Architecture](docs/architecture.md): components, the run lifecycle, IAM, logging.
- [Threat model](docs/threat-model.md): threats, mitigations and their status, on one page.
- [Runbook](docs/runbook.md): reading a failed run, alarm response, every failure outcome and the
  test that covers it.
- [Benchmark](docs/benchmark.md): measured results only, each with its command and date.
- [Spec](02_jobpermit_SPEC.md): the full scope and milestones.
