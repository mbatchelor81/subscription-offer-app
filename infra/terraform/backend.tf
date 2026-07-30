################################################################################
# S3 Backend – remote state with DynamoDB locking
#
# The bucket and lock table are created by infra/terraform/bootstrap/ (applied
# once). Migrating an existing local state onto this backend:
#   terraform init -migrate-state
# See docs/runbook.md → "Terraform Remote State (S3 + DynamoDB)".
################################################################################

terraform {
  backend "s3" {
    bucket         = "subscription-offer-app-tfstate"
    key            = "infra/terraform.tfstate"
    region         = "us-east-1"
    encrypt        = true
    dynamodb_table = "subscription-offer-app-tflock"
  }
}
