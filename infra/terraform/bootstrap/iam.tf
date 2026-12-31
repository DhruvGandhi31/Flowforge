# Two IAM pieces live here, outside the app stack, so the app (and CI) cannot change them:
# 1. The permission boundary: the most any runtime role (Lambda, Step Functions) can ever do.
# 2. The CI deploy role: assumable only from GitHub Actions jobs in one repo + environment, and
#    able to create IAM roles only under the runtime prefix and only with the boundary attached.

locals {
  r                 = var.region
  a                 = local.account_id
  runtime_roles_arn = "${local.arn_prefix}:iam::${local.a}:role/${local.runtime_role_prefix}*"
  artefacts_bucket  = "${local.arn_prefix}:s3:::${var.project}-artefacts-${local.a}-${local.r}"
  project_tables    = "${local.arn_prefix}:dynamodb:${local.r}:${local.a}:table/${var.project}-*"
  project_functions = "${local.arn_prefix}:lambda:${local.r}:${local.a}:function:${var.project}-*"
  project_machines  = "${local.arn_prefix}:states:${local.r}:${local.a}:stateMachine:${var.project}-*"
  project_execs     = "${local.arn_prefix}:states:${local.r}:${local.a}:execution:${var.project}-*:*"
  project_schedules = "${local.arn_prefix}:scheduler:${local.r}:${local.a}:schedule/${var.project}-*/*"
  log_group_prefix  = "${local.arn_prefix}:logs:${local.r}:${local.a}:log-group:"
  log_delivery_actions = [
    "logs:CreateLogDelivery",
    "logs:GetLogDelivery",
    "logs:UpdateLogDelivery",
    "logs:DeleteLogDelivery",
    "logs:ListLogDeliveries",
    "logs:PutResourcePolicy",
    "logs:DescribeResourcePolicies",
    "logs:DescribeLogGroups",
  ]
}

# --- Permission boundary for runtime roles ----------------------------------------------------

data "aws_iam_policy_document" "runtime_boundary" {
  statement {
    sid = "ProjectTables"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:Query",
      "dynamodb:Scan",
      "dynamodb:ConditionCheckItem",
    ]
    resources = [local.project_tables]
  }

  statement {
    sid       = "ArtefactObjects"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${local.artefacts_bucket}/*"]
  }

  statement {
    sid       = "ArtefactBucketList"
    actions   = ["s3:ListBucket"]
    resources = [local.artefacts_bucket]
  }

  statement {
    sid = "ProjectStateMachines"
    actions = [
      "states:StartExecution",
      "states:DescribeExecution",
      "states:StopExecution",
      "states:SendTaskSuccess",
      "states:SendTaskFailure",
    ]
    resources = [local.project_machines, local.project_execs]
  }

  statement {
    sid       = "ProjectSchedules"
    actions   = ["scheduler:CreateSchedule", "scheduler:UpdateSchedule", "scheduler:DeleteSchedule"]
    resources = [local.project_schedules]
  }

  statement {
    sid       = "PassOnlyTheSchedulerRole" # the single IAM action any runtime role can hold
    actions   = ["iam:PassRole"]
    resources = ["${local.arn_prefix}:iam::${local.a}:role/${local.runtime_role_prefix}scheduler"]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["scheduler.amazonaws.com"]
    }
  }

  statement {
    sid       = "InvokeProjectFunctions"
    actions   = ["lambda:InvokeFunction"]
    resources = [local.project_functions]
  }

  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_group_prefix}/aws/lambda/${var.project}-*"]
  }

  statement {
    sid       = "VendedLogDelivery" # Step Functions logging; these actions take no resource ARN
    actions   = local.log_delivery_actions
    resources = ["*"]
  }
}

resource "aws_iam_policy" "runtime_boundary" {
  name        = local.boundary_name
  description = "Permission boundary for every JobPermit runtime role."
  policy      = data.aws_iam_policy_document.runtime_boundary.json
}

# --- CI deploy role (GitHub OIDC) -------------------------------------------------------------

data "aws_iam_policy_document" "deploy_trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [local.oidc_provider_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.github_oidc_url}:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.github_oidc_url}:sub"
      values   = ["repo:${var.github_repository}:environment:${var.github_environment}"]
    }
  }
}

data "aws_iam_policy_document" "deploy" {
  statement {
    sid       = "StateBucketList"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.state.arn]
  }

  statement {
    sid       = "AppStateObjects"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.state.arn}/app/*"]
  }

  statement {
    sid = "TablesControlPlaneOnly"
    actions = [
      "dynamodb:CreateTable",
      "dynamodb:DeleteTable",
      "dynamodb:UpdateTable",
      "dynamodb:Describe*",
      "dynamodb:List*",
      "dynamodb:TagResource",
      "dynamodb:UntagResource",
      "dynamodb:UpdateContinuousBackups",
      "dynamodb:UpdateTimeToLive",
    ]
    resources = [local.project_tables]
  }

  statement {
    sid       = "ArtefactBucketConfigOnly" # bucket ARN only: no access to the objects in it
    actions   = ["s3:*"]
    resources = [local.artefacts_bucket]
  }

  statement {
    sid       = "ProjectFunctions"
    actions   = ["lambda:*"]
    resources = [local.project_functions]
  }

  statement {
    sid       = "ProjectStateMachines"
    actions   = ["states:*"]
    resources = [local.project_machines, local.project_execs]
  }

  statement {
    sid = "ScheduleGroup"
    actions = [
      "scheduler:CreateScheduleGroup",
      "scheduler:DeleteScheduleGroup",
      "scheduler:GetScheduleGroup",
      "scheduler:ListTagsForResource",
      "scheduler:TagResource",
      "scheduler:UntagResource",
      "scheduler:DeleteSchedule", # deleting a group deletes its schedules
    ]
    resources = [
      "${local.arn_prefix}:scheduler:${local.r}:${local.a}:schedule-group/${var.project}-*",
      local.project_schedules,
    ]
  }

  statement {
    sid = "ExecutionEventRule"
    actions = [
      "events:PutRule",
      "events:DeleteRule",
      "events:DescribeRule",
      "events:PutTargets",
      "events:RemoveTargets",
      "events:ListTargetsByRule",
      "events:ListTagsForResource",
      "events:TagResource",
      "events:UntagResource",
    ]
    resources = ["${local.arn_prefix}:events:${local.r}:${local.a}:rule/${var.project}-*"]
  }

  statement {
    sid = "HttpApis"
    actions = [
      "apigateway:GET",
      "apigateway:POST",
      "apigateway:PUT",
      "apigateway:PATCH",
      "apigateway:DELETE",
      "apigateway:TagResource",
      "apigateway:UntagResource",
    ]
    resources = [
      "${local.arn_prefix}:apigateway:${local.r}::/apis",
      "${local.arn_prefix}:apigateway:${local.r}::/apis/*",
      "${local.arn_prefix}:apigateway:${local.r}::/tags/*",
    ]
  }

  statement {
    sid = "ProjectLogGroups"
    actions = [
      "logs:CreateLogGroup",
      "logs:DeleteLogGroup",
      "logs:PutRetentionPolicy",
      "logs:DeleteRetentionPolicy",
      "logs:TagResource",
      "logs:UntagResource",
      "logs:ListTagsForResource",
      "logs:TagLogGroup",
      "logs:UntagLogGroup",
      "logs:ListTagsLogGroup",
    ]
    resources = [
      "${local.log_group_prefix}/aws/lambda/${var.project}-*",
      "${local.log_group_prefix}/aws/vendedlogs/states/${var.project}-*",
      "${local.log_group_prefix}/aws/apigateway/${var.project}-*",
    ]
  }

  statement {
    sid       = "LogReadsAndDelivery" # API Gateway access logs and Step Functions logging setup
    actions   = local.log_delivery_actions
    resources = ["*"]
  }

  statement {
    sid = "ProjectAlarms"
    actions = [
      "cloudwatch:PutMetricAlarm",
      "cloudwatch:DeleteAlarms",
      "cloudwatch:TagResource",
      "cloudwatch:UntagResource",
      "cloudwatch:ListTagsForResource",
    ]
    resources = ["${local.arn_prefix}:cloudwatch:${local.r}:${local.a}:alarm:${var.project}-*"]
  }

  statement {
    sid       = "DescribeAlarms"
    actions   = ["cloudwatch:DescribeAlarms"]
    resources = ["*"]
  }

  statement {
    sid       = "ProjectTopics"
    actions   = ["sns:*"]
    resources = ["${local.arn_prefix}:sns:${local.r}:${local.a}:${var.project}-*"]
  }

  statement {
    sid = "RuntimeRolesOnlyWithBoundary"
    actions = [
      "iam:CreateRole",
      "iam:PutRolePolicy",
      "iam:DeleteRolePolicy",
      "iam:AttachRolePolicy",
      "iam:DetachRolePolicy",
    ]
    resources = [local.runtime_roles_arn]
    condition {
      test     = "StringEquals"
      variable = "iam:PermissionsBoundary"
      values   = [aws_iam_policy.runtime_boundary.arn]
    }
  }

  statement {
    sid = "RuntimeRolesReadAndTidy"
    actions = [
      "iam:GetRole",
      "iam:DeleteRole",
      "iam:TagRole",
      "iam:UntagRole",
      "iam:UpdateRole",
      "iam:UpdateRoleDescription",
      "iam:UpdateAssumeRolePolicy",
      "iam:GetRolePolicy",
      "iam:ListRolePolicies",
      "iam:ListAttachedRolePolicies",
      "iam:ListInstanceProfilesForRole",
      "iam:ListRoleTags",
    ]
    resources = [local.runtime_roles_arn]
  }

  statement {
    sid       = "PassRuntimeRolesToServices"
    actions   = ["iam:PassRole"]
    resources = [local.runtime_roles_arn]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["lambda.amazonaws.com", "states.amazonaws.com"]
    }
  }

  statement {
    sid       = "BoundaryCannotBeRemoved"
    effect    = "Deny"
    actions   = ["iam:DeleteRolePermissionsBoundary", "iam:PutRolePermissionsBoundary"]
    resources = ["*"]
  }
}

resource "aws_iam_role" "deploy" {
  name                 = "${var.project}-ci-deploy"
  description          = "Assumed by GitHub Actions (OIDC) to deploy the JobPermit app stack."
  assume_role_policy   = data.aws_iam_policy_document.deploy_trust.json
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "deploy" {
  name   = "deploy-app-stack"
  role   = aws_iam_role.deploy.id
  policy = data.aws_iam_policy_document.deploy.json
}
