# Benchmark and acceptance results

Every figure here comes from a command that was actually run, with its date. Results on
synthetic data are labelled synthetic.

## Acceptance targets (from the spec)

| Target | Status |
|---|---|
| 50 mock runs reconcile to terminal states | not measured yet (deployed path, M2/M3) |
| Duplicate submission with the same idempotency key = one logical run | not built yet (M3) |
| Failure injection (task timeout, malformed spec, task crash) each has a documented outcome | outcomes documented for the **local runner** in [runbook.md](runbook.md); deployed injection tests in M3 |
| Negative authorisation tests all denied | not built yet (M4) |
| Injection fixture cannot make the LLM task use a tool outside the allowlist | not built yet (M4) |
| Bad script spec (wildcard IAM request, undeclared secret) rejected | not built yet (M5) |
| Observed cost per run | not measured yet (needs the deployed path and a real model, M2/M4) |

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
