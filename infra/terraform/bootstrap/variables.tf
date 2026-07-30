variable "aws_region" {
  description = "AWS region hosting the state bucket and lock table"
  type        = string
  default     = "us-east-1"
}

variable "project_name" {
  description = "Project name used as a prefix for resource naming"
  type        = string
  default     = "subscription-offer-app"
}

variable "environment" {
  description = "Deployment environment tag applied to backend resources"
  type        = string
  default     = "shared"
}

variable "state_bucket_name" {
  description = "Name of the S3 bucket holding Terraform state (must match backend.tf)"
  type        = string
  default     = "subscription-offer-app-tfstate"
}

variable "lock_table_name" {
  description = "Name of the DynamoDB table used for state locking (must match backend.tf)"
  type        = string
  default     = "subscription-offer-app-tflock"
}

variable "noncurrent_version_expiration_days" {
  description = "Days to retain non-current state file versions before expiring them"
  type        = number
  default     = 90
}

variable "force_destroy_state_bucket" {
  description = "Allow deleting the state bucket while it still contains objects. Keep false outside of throwaway environments."
  type        = bool
  default     = false
}
