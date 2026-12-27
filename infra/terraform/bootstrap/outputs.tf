output "region" {
  value = var.region
}

output "state_bucket" {
  description = "Use as the app stack's backend bucket (backend.hcl / TF_STATE_BUCKET)."
  value       = aws_s3_bucket.state.bucket
}

output "deploy_role_arn" {
  description = "Set as the GitHub variable AWS_DEPLOY_ROLE_ARN."
  value       = aws_iam_role.deploy.arn
}

output "runtime_boundary_arn" {
  value = aws_iam_policy.runtime_boundary.arn
}
