# All functions (see also schedules.tf) ship the same package (scripts/build_lambda.py) with different handlers.

resource "aws_cloudwatch_log_group" "api" {
  name              = "/aws/lambda/${local.api_function_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/aws/lambda/${local.worker_function_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "api" {
  function_name    = local.api_function_name
  description      = "JobPermit control API (FastAPI via Mangum)."
  role             = aws_iam_role.api.arn
  filename         = var.lambda_zip_path
  source_code_hash = filebase64sha256(var.lambda_zip_path)
  handler          = "jobpermit_api.lambda_handler.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 512
  timeout          = 29 # HTTP API integrations time out at 30 s

  environment {
    variables = merge(local.lambda_env, {
      JOBPERMIT_STATE_MACHINE_ARN   = local.state_machine_arn
      JOBPERMIT_APPROVER_ARNS       = join(" ", var.approver_arns)
      JOBPERMIT_SCHEDULE_GROUP      = aws_scheduler_schedule_group.workflows.name
      JOBPERMIT_SCHEDULE_TARGET_ARN = aws_lambda_function.schedule_trigger.arn
      JOBPERMIT_SCHEDULE_ROLE_ARN   = aws_iam_role.scheduler.arn
    })
  }

  logging_config {
    log_format            = "JSON" # `extra=` fields (run_id, workflow, ...) become JSON keys
    log_group             = aws_cloudwatch_log_group.api.name
    application_log_level = "INFO"
    system_log_level      = "WARN"
  }

  depends_on = [aws_iam_role_policy.api]
}

resource "aws_lambda_function" "worker" {
  function_name    = local.worker_function_name
  description      = "JobPermit worker: runs one workflow step, records an approval request, or finalizes a run."
  role             = aws_iam_role.worker.arn
  filename         = var.lambda_zip_path
  source_code_hash = filebase64sha256(var.lambda_zip_path)
  handler          = "jobpermit_worker.handler.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 512
  timeout          = var.worker_timeout_seconds

  environment {
    variables = local.lambda_env
  }

  logging_config {
    log_format            = "JSON"
    log_group             = aws_cloudwatch_log_group.worker.name
    application_log_level = "INFO"
    system_log_level      = "WARN"
  }

  depends_on = [aws_iam_role_policy.worker]
}

resource "aws_cloudwatch_log_group" "state_machine" {
  name              = "/aws/vendedlogs/states/${local.state_machine_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_sfn_state_machine" "runs" {
  name     = local.state_machine_name
  role_arn = aws_iam_role.step_functions.arn
  type     = "STANDARD"
  definition = templatefile("${path.module}/state_machine.asl.json", {
    worker_function_arn = aws_lambda_function.worker.arn
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.state_machine.arn}:*"
    include_execution_data = false # never log run inputs or outputs
    level                  = "ERROR"
  }

  depends_on = [aws_iam_role_policy.step_functions]
}
