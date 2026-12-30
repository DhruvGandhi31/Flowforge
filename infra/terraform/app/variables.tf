variable "region" {
  type    = string
  default = "ap-southeast-2"
}

variable "project" {
  type    = string
  default = "flowforge"
}

variable "environment" {
  type    = string
  default = "dev"
}

variable "alert_email" {
  description = "Email address subscribed to the run-failure alarm. Keep it in terraform.tfvars."
  type        = string
}

variable "approver_arns" {
  description = "IAM identity ARNs allowed to approve side-effecting steps, exactly as API Gateway reports them. Empty: nobody can approve. Replaced by the Cognito approver group in Milestone 4."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for arn in var.approver_arns : can(regex("^arn:aws[a-z-]*:(iam|sts)::[0-9]{12}:(user|assumed-role)/[^*\\s]+$", arn))])
    error_message = "Each approver must be a full IAM user or assumed-role ARN, with no wildcards."
  }
}

variable "lambda_zip_path" {
  description = "Deployment package built by scripts/build_lambda.py."
  type        = string
  default     = "../../../build/lambda.zip"
}

variable "log_retention_days" {
  type    = number
  default = 14
}

variable "artefact_retention_days" {
  description = "Run artefacts in S3 are deleted after this many days."
  type        = number
  default     = 30
}

variable "worker_timeout_seconds" {
  description = "Upper bound for one step; a run's max_runtime_seconds also applies."
  type        = number
  default     = 300
}

variable "api_throttle_rate" {
  description = "Steady-state requests per second allowed by the HTTP API (cost guard)."
  type        = number
  default     = 5
}

variable "api_throttle_burst" {
  type    = number
  default = 10
}

variable "force_destroy_artefacts" {
  description = "Let terraform destroy delete the artefact bucket even when it holds objects."
  type        = bool
  default     = true
}
