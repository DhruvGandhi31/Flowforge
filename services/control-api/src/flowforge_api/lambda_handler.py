"""Control API Lambda entry point (API Gateway HTTP API -> Mangum -> FastAPI).

Built once per execution environment: DynamoDB store, Step Functions executor, settings from the
environment variables Terraform sets.
"""

import boto3
from mangum import Mangum

from flowforge_api.app import create_app
from flowforge_api.executor import StepFunctionsExecutor
from flowforge_worker.settings import Settings
from flowforge_worker.store import DynamoStore

_settings = Settings.from_env()
if not _settings.state_machine_arn:
    raise RuntimeError("missing environment variable FLOWFORGE_STATE_MACHINE_ARN")
_store = DynamoStore.from_settings(_settings)
_executor = StepFunctionsExecutor(
    boto3.client("stepfunctions"), _settings.state_machine_arn, _store
)

handler = Mangum(create_app(store=_store, executor=_executor), lifespan="off")
