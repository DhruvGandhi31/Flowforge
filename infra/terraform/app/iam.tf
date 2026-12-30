# Runtime roles: one per component, least privilege, each under the bootstrap permission boundary.
# None of them can create or change IAM resources.

data "aws_iam_policy_document" "lambda_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# --- Control API ------------------------------------------------------------------------------

resource "aws_iam_role" "api" {
  name                 = "${local.role_prefix}control-api"
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = local.boundary_arn
}

data "aws_iam_policy_document" "api" {
  statement {
    sid       = "Registry"
    actions   = ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"]
    resources = [aws_dynamodb_table.workflows.arn]
  }

  statement {
    sid       = "Runs"
    actions   = ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.runs.arn, "${aws_dynamodb_table.runs.arn}/index/*"]
  }

  statement {
    sid       = "StartAndResumeRuns"
    actions   = ["states:StartExecution", "states:SendTaskSuccess", "states:SendTaskFailure"]
    resources = [local.state_machine_arn]
  }

  statement {
    sid       = "WorkflowSchedules"
    actions   = ["scheduler:CreateSchedule", "scheduler:UpdateSchedule", "scheduler:DeleteSchedule"]
    resources = ["${local.arn_prefix}:scheduler:${var.region}:${local.account_id}:schedule/${aws_scheduler_schedule_group.workflows.name}/*"]
  }

  statement {
    sid       = "GiveSchedulesTheirOneRole" # pre-created and only able to invoke the trigger Lambda
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.scheduler.arn]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["scheduler.amazonaws.com"]
    }
  }

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.api.arn}:*"]
  }
}

resource "aws_iam_role_policy" "api" {
  name   = "control-api"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api.json
}

# --- Worker -----------------------------------------------------------------------------------

resource "aws_iam_role" "worker" {
  name                 = "${local.role_prefix}worker"
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  permissions_boundary = local.boundary_arn
}

data "aws_iam_policy_document" "worker" {
  statement {
    sid       = "ReadRegistry"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.workflows.arn]
  }

  statement {
    sid       = "UpdateRuns"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:PutItem"]
    resources = [aws_dynamodb_table.runs.arn]
  }

  statement {
    sid       = "RunArtefacts"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.artefacts.arn}/runs/*"]
  }

  statement {
    sid       = "PublishApprovedReports"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.artefacts.arn}/published/*"]
  }

  statement {
    sid       = "ListRunArtefacts" # lets a missing object read as 404 instead of 403
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.artefacts.arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["runs/*"]
    }
  }

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.worker.arn}:*"]
  }
}

resource "aws_iam_role_policy" "worker" {
  name   = "worker"
  role   = aws_iam_role.worker.id
  policy = data.aws_iam_policy_document.worker.json
}

# --- Step Functions ---------------------------------------------------------------------------

data "aws_iam_policy_document" "step_functions_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["states.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "step_functions" {
  name                 = "${local.role_prefix}step-functions"
  assume_role_policy   = data.aws_iam_policy_document.step_functions_trust.json
  permissions_boundary = local.boundary_arn
}

data "aws_iam_policy_document" "step_functions" {
  statement {
    sid       = "InvokeWorker"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.worker.arn, "${aws_lambda_function.worker.arn}:*"]
  }

  statement {
    sid = "VendedLogDelivery" # these actions take no resource ARN
    actions = [
      "logs:CreateLogDelivery",
      "logs:GetLogDelivery",
      "logs:UpdateLogDelivery",
      "logs:DeleteLogDelivery",
      "logs:ListLogDeliveries",
      "logs:PutResourcePolicy",
      "logs:DescribeResourcePolicies",
      "logs:DescribeLogGroups",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "step_functions" {
  name   = "step-functions"
  role   = aws_iam_role.step_functions.id
  policy = data.aws_iam_policy_document.step_functions.json
}
