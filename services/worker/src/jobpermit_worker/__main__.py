"""Local runner CLI: ``python -m jobpermit_worker workflows/security-event-summary.yaml``.

Validates the spec, runs it in-process with the offline model stub, prints the run record as
JSON. A side-effecting step fails unless ``--approve`` is given; locally it publishes nowhere.
Exit code 0 if the run succeeded, 1 if it failed or timed out, 2 if the spec is invalid.
"""

import argparse
import logging
import sys
from pathlib import Path

from jobpermit_schema import RunStatus, SpecValidationError, parse_spec
from jobpermit_worker.runner import run_workflow


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jobpermit_worker", description=__doc__)
    parser.add_argument("spec", type=Path, help="workflow spec YAML file")
    parser.add_argument("--approve", action="store_true", help="approve the side-effecting step")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")

    try:
        spec = parse_spec(args.spec.read_text(encoding="utf-8"))
    except SpecValidationError as exc:
        for issue in exc.issues:
            print(f"{issue.loc or '<root>'}: {issue.msg}", file=sys.stderr)
        return 2
    record = run_workflow(spec, approve_side_effects=args.approve)
    print(record.model_dump_json(indent=2))
    return 0 if record.status == RunStatus.SUCCEEDED else 1


if __name__ == "__main__":
    sys.exit(main())
