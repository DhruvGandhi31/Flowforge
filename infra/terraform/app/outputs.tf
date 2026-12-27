output "region" {
  value = var.region
}

output "api_endpoint" {
  description = "Base URL of the control API (requests must be SigV4-signed)."
  value       = aws_apigatewayv2_api.http.api_endpoint
}

output "state_machine_arn" {
  value = aws_sfn_state_machine.runs.arn
}

output "artefacts_bucket" {
  value = aws_s3_bucket.artefacts.bucket
}

output "workflows_table" {
  value = aws_dynamodb_table.workflows.name
}

output "runs_table" {
  value = aws_dynamodb_table.runs.name
}
