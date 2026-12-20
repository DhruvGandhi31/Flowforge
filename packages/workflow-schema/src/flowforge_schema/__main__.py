"""Validate workflow spec files: ``python -m flowforge_schema workflows/*.yaml``.

Exit code 0 if every file is valid, 1 otherwise.
"""

import argparse
import sys
from pathlib import Path

from flowforge_schema.loader import SpecValidationError, parse_spec


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m flowforge_schema", description=__doc__)
    parser.add_argument("files", nargs="+", type=Path, help="workflow spec YAML files")
    args = parser.parse_args(argv)

    failed = 0
    for path in args.files:
        try:
            spec = parse_spec(path.read_text(encoding="utf-8"))
        except SpecValidationError as exc:
            failed += 1
            print(f"INVALID {path}", file=sys.stderr)
            for issue in exc.issues:
                print(f"  {issue.loc or '<root>'}: {issue.msg}", file=sys.stderr)
        else:
            print(f"OK      {path}  {spec.name} v{spec.version}  {spec.digest()}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
