"""Deployed smoke test: register a workflow, submit runs, poll each one to a terminal state.

    API_URL=$(terraform -chdir=infra/terraform/app output -raw api_endpoint)
    python scripts/smoke_test.py --api-url "$API_URL" [--runs N]

Requests are SigV4-signed with your local AWS credentials (the API uses IAM auth until M4).
Prints one JSON line per run and a summary line; exit code 1 if any run did not succeed.
This creates real runs in your account; each one is billed (Lambda, Step Functions, DynamoDB, S3).
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import botocore.session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

ROOT = Path(__file__).resolve().parents[1]
TERMINAL = {"succeeded", "failed", "timed_out"}


class SignedClient:
    def __init__(self, base_url: str, region: str) -> None:
        session = botocore.session.Session()
        credentials = session.get_credentials()
        if credentials is None:
            raise SystemExit("no AWS credentials found")
        self._credentials = credentials
        self._base = base_url.rstrip("/")
        self._region = region

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,  # noqa: ANN401
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        request = AWSRequest(
            method=method,
            url=self._base + path,
            data=data,
            headers={"content-type": "application/json", **(headers or {})},
        )
        SigV4Auth(self._credentials, "execute-api", self._region).add_auth(request)
        prepared = urllib.request.Request(  # noqa: S310 - https URL from terraform output
            request.url, data=data, headers=dict(request.headers), method=method
        )
        try:
            with urllib.request.urlopen(prepared, timeout=30) as response:  # noqa: S310
                return response.status, json.loads(response.read() or b"null")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"null")


def wait_for_run(client: SignedClient, run_id: str, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        status, run = client.call("GET", f"/runs/{run_id}")
        if status != 200:
            raise SystemExit(f"GET /runs/{run_id} returned {status}: {run}")
        if run["status"] in TERMINAL or time.monotonic() > deadline:
            return dict(run)
        time.sleep(2)


def seconds_between(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--region", default="ap-southeast-2")
    parser.add_argument("--spec", type=Path, default=ROOT / "workflows/security-event-summary.yaml")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=300, help="seconds to wait per run")
    args = parser.parse_args()

    client = SignedClient(args.api_url, args.region)
    status, workflow = client.call(
        "POST", "/workflows", {"spec_yaml": args.spec.read_text(encoding="utf-8")}
    )
    if status not in (200, 201):
        raise SystemExit(f"register returned {status}: {workflow}")

    results = []
    for _ in range(args.runs):
        status, submitted = client.call(
            "POST", "/runs", {"workflow": workflow["name"], "version": workflow["version"]}
        )
        if status != 202:
            raise SystemExit(f"submit returned {status}: {submitted}")
        run = wait_for_run(client, submitted["run_id"], args.timeout)
        line = {
            "run_id": run["run_id"],
            "status": run["status"],
            "submit_status": submitted["status"],
            "model_calls": run["model_calls"],
            "seconds_submit_to_finish": seconds_between(
                run["submitted_at"], run.get("finished_at")
            ),
            "steps": {s["step_id"]: s["status"] for s in run["steps"]},
            "artefacts": [s.get("artefact_key") for s in run["steps"] if s.get("artefact_key")],
            "error": run.get("error"),
        }
        print(json.dumps(line))
        results.append(run["status"])

    summary = {s: results.count(s) for s in sorted(set(results))}
    print(json.dumps({"runs": len(results), "by_status": summary}))
    return 0 if summary == {"succeeded": len(results)} else 1


if __name__ == "__main__":
    sys.exit(main())
