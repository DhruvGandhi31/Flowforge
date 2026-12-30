# Threat model (one page)

**Assets:** workflow specs and their policies; run records and artefacts; model budget and cloud
spend; AWS credentials and secrets (none held by the API); approval decisions.

**Trust boundaries:**
- spec authors and operators (untrusted input) -> API Gateway -> control API
- the API -> Step Functions -> worker
- fixture and upstream data -> tasks
- model output -> task results
- CI -> AWS, through the OIDC deploy role

| # | Threat | Mitigation | Status |
|---|---|---|---|
| T1 | A spec smuggles a wider policy past review (duplicate YAML keys, type coercion) | Duplicate keys rejected; strict types; unknown keys rejected | M1, tested |
| T2 | YAML parser abuse (alias bomb, object tags, huge input) | Aliases rejected, `SafeLoader` only, 64 KiB cap | M1, tested |
| T3 | A workflow runs a task outside its allowlist | Checked at registration and again at execution (local and worker) | M1, tested |
| T4 | Path traversal through task params | Bare-identifier fixture names; params re-validated at execution; fixture allowlist | M1, tested |
| T5 | A registered version or registry item is changed after review | Insert-only conditional put (409 on change); worker re-validates the stored spec and refuses a digest mismatch | M1 + M2, tested |
| T6 | Runaway cost or runtime | Per-run budget as a conditional DynamoDB counter; deadline per run capped by the Lambda timeout; 256 KiB outputs; API throttling; budget alert | M2, tested (moto) |
| T7 | Prompt injection makes the LLM call a tool outside the allowlist | Model output is a bounded string, never parsed into actions; event data marked untrusted in the prompt | Partial; tool allowlist and injection test in M4 |
| T8 | Sensitive data leaks through errors or logs | Unexpected exceptions recorded by type only; Step Functions `Cause` never stored; no execution data in Step Functions logs; prompts not logged | M1 + M2, tested |
| T9 | Unauthenticated callers, or someone without the right approving a step | IAM (SigV4) auth on every route. The approver is the gateway-verified IAM identity, checked against an allowlist (empty = nobody). The worker re-checks the stored approval, and the callback token is never returned | M3, tested; Cognito groups in M4 |
| T10 | Duplicate deliveries cause double execution | Conditional run creation; execution name = run id; conditional step claim and finish; finished runs never reopened; at-least-once, not exactly-once; idempotency keys per caller; a retry fences off the earlier attempt | M2 + M3, tested |
| T11 | The API, a task or CI gains broad AWS rights | One least-privilege runtime role per component under a permission boundary; the only runtime IAM action is the API passing one pre-created role to EventBridge Scheduler; the deploy role can create only boundary-carrying `flowforge-runtime-*` roles, trusts one repo + environment, and has no data-plane access | M2 (CI path not yet exercised) |
| T12 | A user script reaches the internet or undeclared secrets | Container Lambda in a VPC with no internet route, boundary, declared secrets only | M5 |
| T13 | Secrets committed to the repo or state | gitleaks on every push and PR (full history); `.env`, `*.tfvars`, `backend.hcl` and state git-ignored; state bucket encrypted, versioned, TLS-only | M2 |

**Accepted for now:**
- Deployed callers need AWS credentials (IAM auth) until Cognito arrives in M4.
- An approver can approve a run they submitted; both identities are recorded on the run.
- Any caller who can register a workflow can also schedule it. The limits are the API throttle, the
  per-run policy and the budget alert.
- A hung task thread inside a warm Lambda can linger after its step was recorded `timed_out`.
