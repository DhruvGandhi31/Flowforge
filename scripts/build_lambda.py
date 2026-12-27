"""Build build/lambda.zip: the deployment package for both Lambda functions.

    python scripts/build_lambda.py

Installs requirements-lambda.txt for the Lambda platform (python3.12, manylinux arm64, binary
wheels only) plus the three FlowForge packages, then writes a deterministic zip (sorted entries,
fixed timestamps) so an unchanged build keeps the same hash and Terraform does not redeploy.
Staging happens in a new temporary directory; nothing is deleted.
"""

import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "build" / "lambda.zip"
LOCAL_PACKAGES = ["packages/workflow-schema", "services/worker", "services/control-api"]
PLATFORM_ARGS = [
    "--platform", "manylinux2014_aarch64",
    "--implementation", "cp",
    "--python-version", "3.12",
    "--only-binary=:all:",
]  # fmt: skip
EXCLUDED_PARTS = {"__pycache__", "bin"}
FIXED_TIME = (1980, 1, 1, 0, 0, 0)


def pip_install(target: Path, *args: str) -> None:
    command = [sys.executable, "-m", "pip", "install", "--quiet", "--target", str(target), *args]
    subprocess.run(command, check=True, cwd=ROOT)  # noqa: S603 - fixed argv, no shell


def write_zip(source: Path, output: Path) -> int:
    files = sorted(
        p
        for p in source.rglob("*")
        if p.is_file() and not EXCLUDED_PARTS & set(p.relative_to(source).parts)
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            info = zipfile.ZipInfo(path.relative_to(source).as_posix(), date_time=FIXED_TIME)
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, path.read_bytes())
    return len(files)


def main() -> int:
    stage = Path(tempfile.mkdtemp(prefix="flowforge-lambda-"))
    pip_install(stage, *PLATFORM_ARGS, "-r", "requirements-lambda.txt")
    pip_install(stage, "--no-deps", *LOCAL_PACKAGES)
    count = write_zip(stage, OUTPUT)
    size_mb = OUTPUT.stat().st_size / 1_000_000
    print(f"wrote {OUTPUT.relative_to(ROOT)} ({count} files, {size_mb:.1f} MB); staged in {stage}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
