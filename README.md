# FlowForge: guardrailed workflow runner

Register versioned, validated YAML workflows, run them manually or on a schedule, see run history and
cost, and approve side-effecting steps, all without handling AWS credentials. The deliverable is the
execution and governance layer, not an agent demo. Full scope: [`02_flowforge_SPEC.md`](02_flowforge_SPEC.md).

## Status

| Milestone | Scope | State |
|---|---|---|
| 1. Local core | Spec schema, validator, local runner, API contract tests | **done (this branch)** |
| 2. Deployed path | Step Functions, Lambda, DynamoDB, Terraform, OIDC CI, budget alert | not started |
| 3. Reliability | Schedules, retries, idempotency, approval gate, failure injection | not started |
| 4. AI + access + UI | Bounded LLM task, Cognito roles, console, security tests (**ship line**) | not started |
| 5. Script task | Container-image Lambda in a no-internet VPC | not started |

Decisions (answered at project start): Cognito user pool with groups `operator` and `approver`;
region `ap-southeast-2`; the Milestone 5 script task runs as a container-image Lambda.

Milestone 1 is local only: no AWS resources, no auth, in-memory storage, and an offline model
stub instead of a real LLM.

## Layout

```
packages/workflow-schema/   flowforge_schema: spec model, validator, strict YAML loader, run records
services/worker/            flowforge_worker: built-in tasks, model budget, local runner (+ fixtures)
services/control-api/       flowforge_api: FastAPI control API (in-memory store in M1)
workflows/                  example workflow specs (validated by the test suite)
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

Runner exit codes: `0` succeeded, `1` failed or timed out, `2` invalid spec.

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

## Control API (Milestone 1 contract)

| Method and path | Success | Errors |
|---|---|---|
| `POST /workflows` `{spec_yaml}` | 201 registered, 200 identical version already registered | 409 same version with different content, 422 invalid spec |
| `GET /workflows` | 200 list of versions | |
| `GET /workflows/{name}/versions/{version}` | 200 version with spec and digest | 404, 422 |
| `POST /runs` `{workflow, version}` | 202 run record | 404 unknown version, 422 |
| `GET /runs?workflow=&limit=` | 200 runs, newest first | 422 |
| `GET /runs/{run_id}` | 200 run record | 404 |

In Milestone 1 `POST /runs` executes synchronously, so the 202 body is usually terminal. From
Milestone 2 it returns `pending`/`running`; clients poll `GET /runs/{run_id}`.

## Teardown

Milestone 1 creates no cloud resources. To remove local state, delete the `.venv/` folder.
