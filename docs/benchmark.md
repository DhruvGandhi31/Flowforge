# Benchmark and acceptance results

Every figure here comes from a command that was actually run, with its date. Results on
synthetic data are labelled synthetic.

## Acceptance targets (from the spec)

| Target | Status |
|---|---|
| 50 mock runs reconcile to terminal states | not measured yet; 3 of 3 deployed smoke runs succeeded (below) |
| Duplicate submission with the same idempotency key = one logical run | not built yet (M3) |
| Failure injection (task timeout, malformed spec, task crash) each has a documented outcome | outcomes documented for the **local runner** in [runbook.md](runbook.md); deployed injection tests in M3 |
| Negative authorisation tests all denied | not built yet (M4) |
| Injection fixture cannot make the LLM task use a tool outside the allowlist | not built yet (M4) |
| Bad script spec (wildcard IAM request, undeclared secret) rejected | not built yet (M5) |
| Observed cost per run | not measured yet (needs billing data and a real model, M4) |

## Milestone 1 runs

**2026-12-20T16:14Z, local Windows 11, Python 3.12.16**

`python -m pytest` reported `115 passed in 5.15s` (re-run: `115 passed in 4.90s`):
- `tests/unit`: 68 tests
- `tests/integration` (API contract): 25 tests
- `tests/security`: 22 tests

The slowest test was the timeout test (1.01s, by design: `max_runtime_seconds: 1`).

**Local runner on the example workflows (synthetic data), same date.** Fixture: 16 synthetic records.
`python -m flowforge_worker workflows/security-event-summary.yaml` returned `succeeded` with
`model_calls: 1`, using the offline stub, so no real model was called. `python -m flowforge_worker
workflows/event-data-quality.yaml` returned `succeeded` and found the planted defects: 1 duplicate
id, 1 missing severity, 1 non-object record.

No latency or cost figures are reported for M1: an in-process local run measures nothing that
carries over to the deployed system.

## Milestone 2 runs

**2026-12-27T12:35Z, deployed in `ap-southeast-2` (synthetic data, offline model stub)**

`python scripts/smoke_test.py --api-url "$API_URL" --runs 3 --timeout 60` exited 0. All 3 runs of
`security-event-summary` v1 were `pending` on submission and ended `succeeded`, each with
`model_calls: 1` and two S3 artefact keys.

| Run | Submit to finish (s) |
|---|---|
| 1 (first ever run after deploy) | 2.19 |
| 2 | 0.52 |
| 3 | 0.49 |

Times come from the run record (`finished_at - submitted_at`). Three sequential runs show that the
path works; they are not a latency benchmark, and no real model was called.

An unsigned `GET /runs` (`curl`, same date) returned 403.
