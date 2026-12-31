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
    state_machine_arn: str | None = None  # control API and schedule trigger
    # Control API only. An empty approver list means nobody can approve.
    approver_arns: frozenset[str] = frozenset()
    schedule_group: str | None = None
    schedule_target_arn: str | None = None
    schedule_role_arn: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Self:
        try:
            return cls(
                workflows_table=env["JOBPERMIT_WORKFLOWS_TABLE"],
                runs_table=env["JOBPERMIT_RUNS_TABLE"],
                artefacts_bucket=env["JOBPERMIT_ARTEFACTS_BUCKET"],
                state_machine_arn=env.get("JOBPERMIT_STATE_MACHINE_ARN"),
                approver_arns=frozenset(env.get("JOBPERMIT_APPROVER_ARNS", "").split()),
                schedule_group=env.get("JOBPERMIT_SCHEDULE_GROUP"),
                schedule_target_arn=env.get("JOBPERMIT_SCHEDULE_TARGET_ARN"),
                schedule_role_arn=env.get("JOBPERMIT_SCHEDULE_ROLE_ARN"),
            )
        except KeyError as exc:
            raise RuntimeError(f"missing environment variable {exc.args[0]}") from None
