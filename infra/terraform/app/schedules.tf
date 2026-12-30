# Schedules: EventBridge Scheduler -> trigger Lambda -> run record + execution. The control API
# creates one schedule per workflow in this group; destroying the group deletes them all.

resource "aws_scheduler_schedule_group" "workflows" {
  name = "${var.project}-workflows"
}

# --- Role the schedules use: it can only invoke the trigger Lambda ------------------------------

data "aws_iam_policy_document" "scheduler_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name                 = "${local.role_prefix}scheduler"
  assume_role_policy   = data.aws_iam_policy_document.scheduler_trust.json
  permissions_boundary = local.boundary_arn
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    sid       = "InvokeTrigger"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.schedule_trigger.arn]
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "scheduler"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}

# --- Trigger Lambda -----------------------------------------------------------------------------

resource "aws_iam_role" "schedule_trigger" {
  name                 = "${local.role_prefix}schedule-trigger"
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = local.boundary_arn
}

data "aws_iam_policy_document" "schedule_trigger" {
  statement {
    sid       = "ReadRegistry"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.workflows.arn]
  }

  statement {
    sid       = "CreateRuns"
    actions   = ["dynamodb:PutItem", "dynamodb:GetItem"]
    resources = [aws_dynamodb_table.runs.arn]
  }

  statement {
    sid       = "StartRuns"
    actions   = ["states:StartExecution"]
    resources = [local.state_machine_arn]
  }

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.schedule_trigger.arn}:*"]
  }
}

resource "aws_iam_role_policy" "schedule_trigger" {
  name   = "schedule-trigger"
  role   = aws_iam_role.schedule_trigger.id
  policy = data.aws_iam_policy_document.schedule_trigger.json
}

resource "aws_cloudwatch_log_group" "schedule_trigger" {
  name              = "/aws/lambda/${local.trigger_function_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "schedule_trigger" {
  function_name    = local.trigger_function_name
  description      = "JobPermit schedule trigger: submits one run per scheduled time."
  role             = aws_iam_role.schedule_trigger.arn
  filename         = var.lambda_zip_path
  source_code_hash = filebase64sha256(var.lambda_zip_path)
  handler          = "flowforge_api.schedule_handler.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 512
  timeout          = 30

  environment {
    variables = merge(local.lambda_env, { FLOWFORGE_STATE_MACHINE_ARN = local.state_machine_arn })
  }

  logging_config {
    log_format            = "JSON"
    log_group             = aws_cloudwatch_log_group.schedule_trigger.name
    application_log_level = "INFO"
    system_log_level      = "WARN"
  }

  depends_on = [aws_iam_role_policy.schedule_trigger]
}
