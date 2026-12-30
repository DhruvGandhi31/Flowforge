"""Deployed reliability check: idempotency, failures, approvals, reconciliation, schedules.

    API_URL=$(terraform -chdir=infra/terraform/app output -raw api_endpoint)
    ARN=$(terraform -chdir=infra/terraform/app output -raw state_machine_arn)
    python scripts/reliability_check.py --api-url "$API_URL" --state-machine-arn "$ARN" [--runs 50]

Your AWS identity must be in ``approver_arns``. This creates real, billed runs and registers a few
``check-*`` workflow versions, which stay in the registry. Some runs fail on purpose, so the
run-failure alarm fires. The one-minute schedule it creates is removed again before it exits.
Prints one JSON line per check; exit code 1 if any check failed.
"""

import argparse
import json
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import boto3
from smoke_test import ROOT, TERMINAL, SignedClient, wait_for_run

VERSION = int(time.time())  # versions are immutable, so each invocation registers new ones
SUMMARY = (ROOT / "workflows/security-event-summary.yaml").read_text(encoding="utf-8")
GATED = (ROOT / "workflows/approved-quality-report.yaml").read_text(encoding="utf-8")


class Checks:
    def __init__(
        self, client: SignedClient, state_machine_arn: str, region: str, runs: int
    ) -> None:
        self.client = client
        self.execution_prefix = state_machine_arn.replace(":stateMachine:", ":execution:")
        self.sfn = boto3.client("stepfunctions", region_name=region)
        self.runs = runs

    def register(self, text: str, name: str, version: int = VERSION, trigger: str = "") -> None:
        lines = []
        for line in text.splitlines():
            if line.startswith("name:"):
                line = f"name: {name}"
            elif line.startswith("version:"):
                line = f"version: {version}"
            elif line.startswith("trigger:") and trigger:
                line = f"trigger: {trigger}"
            lines.append(line)
        status, body = self.client.call("POST", "/workflows", {"spec_yaml": "\n".join(lines)})
        expect(status == 201, f"register {name}: {status} {body}")

    def submit(self, name: str, key: str | None = None, version: int = VERSION) -> tuple[int, Any]:
        """Retries HTTP 429, which the API's own throttle returns under load."""
        headers = {"idempotency-key": key or str(uuid.uuid4())}
        while True:
            result = self.client.call(
                "POST", "/runs", {"workflow": name, "version": version}, headers
            )
            if result[0] != 429:
                return result
            time.sleep(1)

    def wait_until_gated(self, run_id: str) -> None:
        for _ in range(30):
            _, run = self.client.call("GET", f"/runs/{run_id}")
            if run.get("steps") and run["steps"][-1]["status"] == "awaiting_approval":
                return
            time.sleep(1)
        raise AssertionError(f"run {run_id} never waited for approval")

    def decide(self, run_id: str, decision: str) -> tuple[int, Any]:
        path = f"/runs/{run_id}/steps/publish/approval"
        return self.client.call("POST", path, {"decision": decision})

    # --- checks --------------------------------------------------------------------------------

    def duplicate_submission(self) -> dict[str, Any]:
        self.register(SUMMARY, "check-idempotency")
        self.register(SUMMARY, "check-idempotency", VERSION + 1)
        key = str(uuid.uuid4())
        with ThreadPoolExecutor(4) as pool:  # truly concurrent duplicates
            results = list(pool.map(lambda _: self.submit("check-idempotency", key), range(4)))
        statuses = sorted(status for status, _ in results)
        ids = {body["run_id"] for _, body in results}
        expect(statuses == [200, 200, 200, 202] and len(ids) == 1, f"{statuses} {ids}")
        other, _ = self.submit("check-idempotency", key, VERSION + 1)
        expect(other == 409, f"different payload returned {other}")
        return {"submissions": 4, "runs": len(ids), "different_payload": other}

    def malformed_spec(self) -> dict[str, Any]:
        bad = SUMMARY.replace("read_fixture", "run_shell")
        status, _ = self.client.call("POST", "/workflows", {"spec_yaml": bad})
        expect(status == 422, f"returned {status}")
        return {"status": status}

    def failing_task(self) -> dict[str, Any]:
        text = SUMMARY.replace(
            "task: read_fixture", "task: read_fixture\n    params: {fixture: nope}"
        )
        self.register(text, "check-failure")
        _, run = self.submit("check-failure")
        final = wait_for_run(self.client, run["run_id"], 60)
        steps = [s["status"] for s in final["steps"]]
        expect(final["status"] == "failed" and steps == ["failed", "skipped"], str(final))
        return {"status": final["status"], "error": final["error"]["type"], "steps": steps}

    def approval(self) -> dict[str, Any]:
        self.register(GATED, "check-approval")
        out = {}
        for decision, expected in (("approve", "succeeded"), ("reject", "failed")):
            _, run = self.submit("check-approval")
            self.wait_until_gated(run["run_id"])
            status, body = self.decide(run["run_id"], decision)
            expect(status == 200, f"{decision} returned {status} {body}")
            final = wait_for_run(self.client, run["run_id"], 60)
            expect(final["status"] == expected, str(final))
            out[decision] = final["status"]
        return out

    def aborted_execution(self) -> dict[str, Any]:
        self.register(GATED, "check-abort")
        _, run = self.submit("check-abort")
        self.wait_until_gated(run["run_id"])
        self.sfn.stop_execution(executionArn=f"{self.execution_prefix}:{run['run_id']}")
        final = wait_for_run(self.client, run["run_id"], 60)
        expect(final["status"] == "failed" and final["error"]["type"] == "ABORTED", str(final))
        return {"status": final["status"], "error": final["error"]["type"]}

    def schedule(self) -> dict[str, Any]:
        name = "check-schedule"
        self.register(SUMMARY, name, trigger='{schedule: "rate(1 minute)"}')
        try:
            for _ in range(60):
                _, runs = self.client.call("GET", "/runs")  # newest first
                mine = [r for r in runs if r["workflow_name"] == name]
                mine = [r for r in mine if r["workflow_version"] == VERSION]
                if mine:
                    break
                time.sleep(2)
            else:
                raise AssertionError("no scheduled run within 120 s")
        finally:
            self.register(SUMMARY, name, VERSION + 1, trigger="manual")  # removes the schedule
        final = wait_for_run(self.client, mine[0]["run_id"], 60)
        expect(final["trigger_type"] == "schedule", str(final))
        expect(final["status"] == "succeeded", str(final))
        return {"trigger_type": final["trigger_type"], "status": final["status"]}

    def many_runs(self) -> dict[str, Any]:
        self.register(SUMMARY, "check-many")
        with ThreadPoolExecutor(4) as pool:
            submitted = list(pool.map(lambda _: self.submit("check-many"), range(self.runs)))
        expect(all(status == 202 for status, _ in submitted), "a submission was refused")
        ids = {body["run_id"] for _, body in submitted}
        expect(len(ids) == self.runs, "duplicate run ids")
        final: dict[str, str] = {}
        for run_id in ids:
            final[run_id] = wait_for_run(self.client, run_id, 60)["status"]
        by_status = dict(Counter(final.values()))
        expect(set(by_status) <= TERMINAL, str(by_status))
        return {"runs": self.runs, "by_status": by_status}


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def run_check(name: str, check: Callable[[], dict[str, Any]]) -> bool:
    started = time.monotonic()
    try:
        result: dict[str, Any] = {"check": name, "ok": True, **check()}
    except Exception as exc:
        result = {"check": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps({**result, "seconds": round(time.monotonic() - started, 1)}), flush=True)
    return bool(result["ok"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--state-machine-arn", required=True)
    parser.add_argument("--region", default="ap-southeast-2")
    parser.add_argument("--runs", type=int, default=50)
    args = parser.parse_args()
    client = SignedClient(args.api_url, args.region)
    checks = Checks(client, args.state_machine_arn, args.region, args.runs)

    # The schedule check mostly waits, so it overlaps the others; those run one after another to
    # stay under the API throttle.
    with ThreadPoolExecutor(1) as pool:
        scheduled = pool.submit(run_check, "schedule", checks.schedule)
        sequence = ("malformed_spec", "duplicate_submission", "failing_task", "approval")
        ok = [run_check(n, getattr(checks, n)) for n in (*sequence, "aborted_execution")]
        ok.append(run_check("many_runs", checks.many_runs))
        ok.append(scheduled.result())
    return 0 if all(ok) else 1


if __name__ == "__main__":
    sys.exit(main())
