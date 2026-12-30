data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  arn_prefix = "arn:${data.aws_partition.current.partition}"

  # Created by the bootstrap stack. Every role here carries it and is named with this prefix.
  boundary_arn = "${local.arn_prefix}:iam::${local.account_id}:policy/${var.project}-runtime-boundary"
  role_prefix  = "${var.project}-runtime-"

  api_function_name     = "${var.project}-control-api"
  worker_function_name  = "${var.project}-worker"
  trigger_function_name = "${var.project}-schedule-trigger"
  state_machine_name    = "${var.project}-run-executor"
  # Built from names (not resource references) so the API role does not depend on the machine.
  state_machine_arn = "${local.arn_prefix}:states:${var.region}:${local.account_id}:stateMachine:${local.state_machine_name}"

  lambda_env = {
    FLOWFORGE_WORKFLOWS_TABLE  = aws_dynamodb_table.workflows.name
    FLOWFORGE_RUNS_TABLE       = aws_dynamodb_table.runs.name
    FLOWFORGE_ARTEFACTS_BUCKET = aws_s3_bucket.artefacts.bucket
  }
}
