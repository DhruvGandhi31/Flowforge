# Key layout must match services/worker/src/flowforge_worker/store.py.

resource "aws_dynamodb_table" "workflows" {
  name         = "${var.project}-workflows"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "name"
  range_key    = "version"

  attribute {
    name = "name"
    type = "S"
  }

  attribute {
    name = "version"
    type = "N"
  }
}

resource "aws_dynamodb_table" "runs" {
  name         = "${var.project}-runs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "run_id"

  attribute {
    name = "run_id"
    type = "S"
  }

  attribute {
    name = "workflow_name"
    type = "S"
  }

  attribute {
    name = "kind"
    type = "S"
  }

  attribute {
    name = "submitted_key"
    type = "S"
  }

  global_secondary_index {
    name            = "by_workflow"
    projection_type = "ALL"
    key_schema {
      attribute_name = "workflow_name"
      key_type       = "HASH"
    }
    key_schema {
      attribute_name = "submitted_key"
      key_type       = "RANGE"
    }
  }

  global_secondary_index {
    name            = "all_runs"
    projection_type = "ALL"
    key_schema {
      attribute_name = "kind"
      key_type       = "HASH"
    }
    key_schema {
      attribute_name = "submitted_key"
      key_type       = "RANGE"
    }
  }
}

resource "aws_s3_bucket" "artefacts" {
  bucket        = "${var.project}-artefacts-${local.account_id}-${var.region}"
  force_destroy = var.force_destroy_artefacts
}

resource "aws_s3_bucket_public_access_block" "artefacts" {
  bucket                  = aws_s3_bucket.artefacts.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "artefacts" {
  bucket = aws_s3_bucket.artefacts.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "artefacts" {
  bucket = aws_s3_bucket.artefacts.id
  rule {
    id     = "expire-run-artefacts"
    status = "Enabled"
    filter {
      prefix = "runs/"
    }
    expiration {
      days = var.artefact_retention_days
    }
  }
}

data "aws_iam_policy_document" "artefacts_bucket" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.artefacts.arn, "${aws_s3_bucket.artefacts.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "artefacts" {
  bucket = aws_s3_bucket.artefacts.id
  policy = data.aws_iam_policy_document.artefacts_bucket.json
}
