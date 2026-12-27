"""Runtime configuration from environment variables (set by Terraform on each Lambda)."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Self


@dataclass(frozen=True)
class Settings:
    workflows_table: str
    runs_table: str
    artefacts_bucket: str
    state_machine_arn: str | None = None  # control API only

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Self:
        try:
            return cls(
                workflows_table=env["FLOWFORGE_WORKFLOWS_TABLE"],
                runs_table=env["FLOWFORGE_RUNS_TABLE"],
                artefacts_bucket=env["FLOWFORGE_ARTEFACTS_BUCKET"],
                state_machine_arn=env.get("FLOWFORGE_STATE_MACHINE_ARN"),
            )
        except KeyError as exc:
            raise RuntimeError(f"missing environment variable {exc.args[0]}") from None
