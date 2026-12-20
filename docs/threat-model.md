# Threat model (one page)

**Assets:** workflow specs and their policies; run records and artefacts; model budget and cloud
spend; AWS credentials and secrets (none held by the API); approval decisions.

**Trust boundaries:** spec authors and operators (untrusted input) -> control API; run inputs and
fixture data -> tasks; model output -> task results; task code -> AWS (from M2).

| # | Threat | Mitigation | Status |
|---|---|---|---|
| T1 | A spec smuggles a wider policy past review (duplicate YAML keys, type coercion) | Duplicate keys rejected; strict types (`on`, `no`, `"1"`, `1.0` not coerced); unknown keys rejected | M1, tested |
| T2 | YAML parser abuse (alias bomb, object tags, huge input) | Aliases rejected, `SafeLoader` only, 64 KiB cap | M1, tested |
| T3 | A workflow runs a task outside its allowlist | Validated at registration; re-checked by the runner at execution | M1, tested |
| T4 | Path traversal through task params | Fixture names are bare identifiers; runner re-validates params; reader checks a fixture allowlist | M1, tested |
| T5 | A registered version is changed after review | Content digest; same version with a different digest returns 409; runs pin the digest | M1, tested |
| T6 | Runaway cost or runtime | Per-run `max_model_calls` and `max_runtime_seconds` with platform ceilings; outputs capped at 256 KiB | M1 local; deployed limits in M2 |
| T7 | Prompt injection makes the LLM call a tool outside the allowlist | Model output stored only as a bounded string, never parsed into actions; prompt marks event data as untrusted | M1 partial; tool allowlist and injection fixture test in M4 |
| T8 | Sensitive data leaks through errors or logs | Unexpected exceptions recorded and logged by type only; prompts are not logged | M1, tested |
| T9 | An operator approves their own side-effecting step, or roles are bypassed | Cognito groups enforced server-side; approver identity and scope checked before resuming the task token | M3/M4 |
| T10 | Duplicate deliveries cause double execution | Idempotency key on submission, conditional DynamoDB writes, stable task IDs; at-least-once, never claimed exactly-once | M3 |
| T11 | The API or a task gains broad AWS rights | Pre-created per-task-type roles, separate deploy and runtime roles, no IAM admin in the API, OIDC CI | M2 |
| T12 | A user script reaches the internet or undeclared secrets | Container Lambda in a VPC with no internet route (S3 gateway endpoint only), permission boundary, declared secrets only | M5 |
| T13 | Secrets committed to the repo | Secret scanning in CI; `.env` ignored; config via env vars and Secrets Manager | `.gitignore` in M1; CI scan in M2 |

**Accepted for M1:** no authentication (local only), in-memory state, and in-process timeouts that
cannot kill a hung task thread (the run is marked `timed_out` and the thread is left as a daemon).
Step Functions and Lambda timeouts replace this in M2.
