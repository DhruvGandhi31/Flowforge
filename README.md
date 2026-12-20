# FlowForge: guardrailed workflow runner

Register versioned, validated YAML workflows, run them manually or on a schedule, see run history and
cost, and approve side-effecting steps, all without handling AWS credentials. The deliverable is the
execution and governance layer, not an agent demo. Full scope: [`02_flowforge_SPEC.md`](02_flowforge_SPEC.md).

## Status

| Milestone | Scope | State |
|---|---|---|
| 1. Local core | Spec schema, validator, local runner, API contract tests | done |
| 2. Deployed path | Step Functions, Lambda, DynamoDB, Terraform, OIDC CI, budget alert | **built (this branch)** |
| 3. Reliability | Schedules, retries, idempotency, approval gate, failure injection | not started |
| 4. AI + access + UI | Bounded LLM task, Cognito roles, console, security tests (**ship line**) | not started |
| 5. Script task | Container-image Lambda in a no-internet VPC | not started |

Decisions (answered at project start): Cognito user pool with groups `operator` and `approver`;
region `ap-southeast-2`; the Milestone 5 script task runs as a container-image Lambda.

Where things stand after Milestone 2:
- **Deployed path:** API Gateway (IAM auth) -> control API Lambda -> DynamoDB -> Step Functions ->
  worker Lambda -> S3 artefacts.
- **Not yet:** Cognito login (M4), retries and schedules (M3), and a real LLM. An offline model stub
  stands in for the LLM until M4.

## Layout

```
packages/workflow-schema/   flowforge_schema: spec model, validator, strict YAML loader, run/registry records
services/worker/            flowforge_worker: tasks, step runner, worker Lambda, DynamoDB/S3 store
services/control-api/       flowforge_api: FastAPI control API, executors, Lambda entry point
workflows/                  example workflow specs (validated by the test suite)
infra/terraform/bootstrap/  state bucket, CI deploy role (OIDC), permission boundary, budget alert
infra/terraform/app/        tables, bucket, Lambdas, state machine, HTTP API, alarm
scripts/                    build_lambda.py (deployment zip), smoke_test.py (deployed check)
.github/workflows/          ci.yml (lint, types, tests, terraform, gitleaks), deploy.yml (manual, OIDC)
tests/{unit,integration,security}/
docs/                       architecture, threat model, runbook, benchmark
```

## Local development

Needs Python 3.12. From the repo root:

```bash
python3.12 -m venv .venv                 # Windows: py -3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt   # Windows: .venv\Scripts\python

python -m pytest                         # all tests
ruff check . && ruff format --check .    # lint
mypy -p flowforge_schema -p flowforge_worker -p flowforge_api   # types (strict)
```

Validate specs and run one locally (offline model stub, no network):

```bash
python -m flowforge_schema workflows/*.yaml                    # exit 1 if any spec is invalid
python -m flowforge_worker workflows/security-event-summary.yaml   # prints the run record as JSON
```

Runner exit codes: `0` succeeded, `1` failed or timed out, `2` invalid spec. Tests for the AWS
code run against moto (in-process fakes), so the test suite never touches a real account.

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

Built-in tasks: `read_fixture`, `summarise_events`, `data_quality_report`
(params: `required_fields: [...]`). Unknown keys anywhere are rejected. See
[docs/architecture.md](docs/architecture.md#validation-rules) for the full rule list.

## Control API

| Method and path | Success | Errors |
|---|---|---|
| `POST /workflows` `{spec_yaml}` | 201 registered, 200 identical version already registered | 409 same version with different content, 422 invalid spec |
| `GET /workflows` | 200 list of versions | |
| `GET /workflows/{name}/versions/{version}` | 200 version with spec and digest | 404, 422 |
| `POST /runs` `{workflow, version}` | 202 run record | 404 unknown version, 422 |
| `GET /runs?workflow=&limit=` | 200 runs, newest first | 422 |
| `GET /runs/{run_id}` | 200 run record | 404 |

**Deployed:** `POST /runs` stores a `pending` run, starts a Step Functions execution and returns
`pending`; poll `GET /runs/{run_id}`. Step outputs are in S3; the record carries each
`artefact_key`. **Locally** (`create_app()` defaults), the run finishes inside the request.
Deployed requests must be SigV4-signed (IAM auth) until M4.

## Deploy (AWS)

You need Terraform >= 1.10, AWS credentials with admin rights for the one-time bootstrap, and
Python 3.12. Everything goes to `ap-southeast-2`.

1. **Bootstrap (once, from your machine).**
   ```bash
   cd infra/terraform/bootstrap
   cp terraform.tfvars.example terraform.tfvars   # set github_repository, alert_email
   terraform init && terraform apply
   ```
   Outputs: `state_bucket`, `deploy_role_arn`. Confirm the budget emails when they arrive.
2. **App stack.**
   ```bash
   python scripts/build_lambda.py                 # writes build/lambda.zip
   cd infra/terraform/app
   cp backend.hcl.example backend.hcl             # bucket = <state_bucket output>
   cp terraform.tfvars.example terraform.tfvars   # alert_email
   terraform init -backend-config=backend.hcl && terraform apply
   ```
   AWS emails an SNS subscription confirmation for the run-failure alarm; confirm it.
3. **Smoke test.** This creates real, billed runs.
   ```bash
   python scripts/smoke_test.py --api-url "$(terraform -chdir=infra/terraform/app output -raw api_endpoint)"
   ```
4. **CI deploys (optional).**
   - In GitHub, create the environment `dev` and give it required reviewers.
   - Set the repository variables `AWS_REGION`, `AWS_DEPLOY_ROLE_ARN` and `TF_STATE_BUCKET`.
   - Set the `dev` environment variable `ALERT_EMAIL`.
   - Then run the **deploy** workflow manually, choosing `plan` or `apply`.

Cost tags: every resource carries `Project=flowforge`. To see per-project cost, activate the
`Project` tag under Billing > Cost allocation tags; that is a manual, one-time step.

## Teardown

Remove the app stack first, then bootstrap. Run both yourself.

```bash
cd infra/terraform/app && terraform destroy         # tables, bucket (+ artefacts), Lambdas, API, alarm
cd ../bootstrap && terraform destroy                # deploy role, boundary, budget, state bucket
```

- **State bucket:** it is versioned, so bootstrap's destroy fails while old state versions remain.
  Empty it first, all versions included, in the S3 console.
- **Shared OIDC provider:** the GitHub provider is shared with your other projects, so bootstrap
  (`create_github_oidc_provider = false`) never deletes it.
- **Log groups:** CloudWatch log groups are Terraform-managed and are deleted with the app stack.
- **Locally:** delete `.venv/` and `build/`.
