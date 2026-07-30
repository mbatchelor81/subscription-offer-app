# Terraform Backend Bootstrap

Creates the remote-state backend consumed by `infra/terraform/backend.tf`:

| Resource | Name | Notes |
|----------|------|-------|
| S3 bucket | `subscription-offer-app-tfstate` | Versioning on, SSE-AES256, full public access block, TLS-only bucket policy, non-current versions expire after 90 days |
| DynamoDB table | `subscription-offer-app-tflock` | `PAY_PER_REQUEST`, hash key `LockID`, SSE + point-in-time recovery |

Both carry `prevent_destroy = true`: losing either one strands the root module's state.

## One-time apply

```bash
cd infra/terraform/bootstrap
terraform init
terraform plan     # expect: 7 to add, 0 to change, 0 to destroy
terraform apply
```

This module keeps **local** state (`bootstrap/terraform.tfstate`, git-ignored) — it
cannot store state in the bucket it creates. Re-running it later is a no-op; if the
local state is lost, re-import rather than re-apply:

```bash
terraform import aws_s3_bucket.tfstate subscription-offer-app-tfstate
terraform import aws_dynamodb_table.tflock subscription-offer-app-tflock
# ...plus the bucket sub-resources, each keyed by bucket name:
terraform import aws_s3_bucket_versioning.tfstate subscription-offer-app-tfstate
terraform import aws_s3_bucket_server_side_encryption_configuration.tfstate subscription-offer-app-tfstate
terraform import aws_s3_bucket_public_access_block.tfstate subscription-offer-app-tfstate
terraform import aws_s3_bucket_policy.tfstate subscription-offer-app-tfstate
terraform import aws_s3_bucket_lifecycle_configuration.tfstate subscription-offer-app-tfstate
```

After the apply, migrate the root module onto the backend — see
[docs/runbook.md → Terraform Remote State](../../../docs/runbook.md#terraform-remote-state-s3--dynamodb).

## Required permissions

The principal running this module needs `s3:CreateBucket`, `s3:PutBucket*`,
`s3:GetBucket*`, `dynamodb:CreateTable`, and `dynamodb:DescribeTable`. The CI
role (`subscription-offer-app-cicd`) is deliberately **not** used here — bootstrap
is a human, one-time operation.
