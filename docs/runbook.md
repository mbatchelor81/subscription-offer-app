# Runbook — Offer Decision Service

## Table of Contents

- [Health Check Endpoints](#health-check-endpoints)
- [Key Configuration Values](#key-configuration-values)
- [Terraform Remote State (S3 + DynamoDB)](#terraform-remote-state-s3--dynamodb)
- [How to Roll Back a Deployment](#how-to-roll-back-a-deployment)
- [Troubleshooting Common Issues](#troubleshooting-common-issues)

---

## Health Check Endpoints

| Endpoint | Method | Expected Response | Purpose |
|----------|--------|-------------------|---------|
| `/healthz` | `GET` | `{"status": "ok"}` (HTTP 200) | Liveness & readiness probe |
| `/docs` | `GET` | Swagger UI (HTTP 200) | API documentation |

**Quick check (local):**

```bash
curl -s http://localhost:8000/healthz | jq .
```

**Quick check (Kubernetes):**

```bash
kubectl -n offer-decision exec deploy/offer-decision-service -- \
  curl -s http://localhost:8000/healthz
```

---

## Key Configuration Values

### Environment Variables

| Variable | Where Set | Description |
|----------|-----------|-------------|
| `APP_ENV` | `.env` / ConfigMap | Environment identifier (`local`, `dev`, `staging`, `prod`) |
| `LOG_LEVEL` | `.env` / ConfigMap | Logging verbosity (`debug`, `info`, `warning`, `error`) |
| `OPENAI_API_KEY` | `.env` / K8s Secret | OpenAI API key for AI-enhanced explanations |
| `NEXT_PUBLIC_API_URL` | `.env` / ConfigMap | Backend URL the frontend calls |
| `DATABASE_URL` | `.env` / K8s Secret | PostgreSQL connection string (optional) |

### Infrastructure Values (Terraform)

| Value | Location | Description |
|-------|----------|-------------|
| ECR Repository URL | `terraform output ecr_repository_url` | Docker image registry endpoint |
| CI/CD Role ARN | `terraform output cicd_role_arn` | GitHub Actions assume-role ARN |
| IRSA Role ARN | `terraform output irsa_role_arn` | EKS workload IAM role ARN |

### Helm Values

Key overrides live in `helm/offer-decision-service/values.yaml`:

- `image.repository` — ECR repository URL
- `image.tag` — Git SHA or semver tag
- `replicaCount` — Number of pod replicas
- `resources.requests/limits` — CPU/memory resource bounds
- `env.*` — Runtime environment variables

---

## Terraform Remote State (S3 + DynamoDB)

State lives in `s3://subscription-offer-app-tfstate/infra/terraform.tfstate`
(us-east-1), locked by the DynamoDB table `subscription-offer-app-tflock`.
Both are created by `infra/terraform/bootstrap/` and referenced by
`infra/terraform/backend.tf`.

### One-time: create the backend

```bash
cd infra/terraform/bootstrap
terraform init
terraform plan      # expect only creates: S3 bucket (+ versioning, SSE,
                    # public access block, policy, lifecycle) and the lock table
terraform apply
```

### One-time: migrate existing local state

Run this from the machine that currently holds `infra/terraform/terraform.tfstate`
— that laptop is the only copy until migration completes.

```bash
cd infra/terraform

# 1. Back up the local state OUTSIDE the repo first. Non-negotiable.
cp terraform.tfstate ~/tfstate-backup-$(date +%Y%m%d%H%M%S).json

# 2. Confirm the state you are about to move is the good one.
terraform state list          # ECR repo, IAM role/policies, etc.
terraform plan                # should be "No changes"; stop here if it is not

# 3. Migrate. Terraform detects the new backend "s3" block and prompts
#    "Do you want to copy existing state to the new backend?" -> yes
terraform init -migrate-state

# 4. Verify the state really landed in S3, then re-plan against it.
aws s3 ls s3://subscription-offer-app-tfstate/infra/
terraform state list
terraform plan                # must still be "No changes. Your infrastructure matches..."
```

Once step 4 is clean, delete the now-stale local `terraform.tfstate` and
`terraform.tfstate.backup` (keep the off-repo backup from step 1 for a while).
Every other engineer just runs `terraform init` and picks up the shared state.

### If the migration is interrupted

Symptoms: the process is killed mid-copy, credentials expire, or `init` fails
after writing a partial object. Work through these in order.

1. **Do not re-run `apply`.** A half-migrated state can make Terraform believe
   existing resources are absent and propose recreating the ECR repos, the
   `subscription-offer-app-cicd` role, or the EKS bindings. Never accept a plan
   that shows destroy/replace for those.

2. **Check what is in the bucket:**
   ```bash
   aws s3 ls s3://subscription-offer-app-tfstate/infra/
   aws s3api list-object-versions \
     --bucket subscription-offer-app-tfstate \
     --prefix infra/terraform.tfstate \
     --query 'Versions[].{Ver:VersionId,When:LastModified,Size:Size}'
   ```
   A zero-byte or missing object means the copy never completed.

3. **Clear a stale lock** (Terraform may have died holding it):
   ```bash
   aws dynamodb scan --table-name subscription-offer-app-tflock
   terraform force-unlock <LOCK_ID>     # only when no one else is running Terraform
   ```

4. **Retry the migration** from the same machine, using the local state that is
   still authoritative:
   ```bash
   rm -rf .terraform            # drops the partially-written backend config
   terraform init -migrate-state
   ```

5. **If the local state was already deleted** and the remote copy is bad,
   restore from S3 versioning (that is why versioning is enabled):
   ```bash
   aws s3api get-object \
     --bucket subscription-offer-app-tfstate \
     --key infra/terraform.tfstate \
     --version-id <GOOD_VERSION_ID> \
     restored.tfstate

   terraform state push restored.tfstate   # after terraform init
   terraform plan                          # must be "No changes"
   ```
   Failing that, use the off-repo backup from step 1: `terraform state push`
   it, then re-plan.

6. **Last resort — nothing recoverable.** Re-import rather than re-create.
   Import IDs for the existing infrastructure:
   ```bash
   terraform import module.ecr.aws_ecr_repository.this offer-decision-service
   terraform import module.iam.aws_iam_role.cicd subscription-offer-app-cicd
   ```
   The account-wide OIDC provider stays out of state
   (`create_oidc_provider = false`). Re-check `terraform plan` shows
   **0 to destroy** before doing anything else.

### Guardrails

- CI never runs `terraform apply` or `terraform destroy` — see
  `.github/workflows/terraform.yml`. Applies are manual, from a workstation.
- The state bucket and lock table carry `prevent_destroy = true`.
- A daily drift-detection job fails when `terraform plan` is non-empty; treat a
  drift alert as "someone changed infra outside Terraform" and reconcile before
  the next apply.
- The CI/CD role gets **read-only** state access (`s3:GetObject`/`ListBucket`,
  `dynamodb:GetItem`) plus describe/get permissions on the managed ECR and IAM
  resources — enough to plan, not enough to apply. CI plans pass `-lock=false`,
  so they cannot strand the DynamoDB lock.
- The PR plan job skips (with a warning and a PR comment) when the role cannot
  be assumed or the state bucket does not exist yet; `fmt`/`validate` still gate
  the PR, and the scheduled drift job stays hard-fail.

---

## How to Roll Back a Deployment

### Option 1: Helm Rollback (Preferred)

```bash
# List recent releases
helm -n offer-decision history offer-decision-service

# Roll back to the previous revision
helm -n offer-decision rollback offer-decision-service

# Roll back to a specific revision
helm -n offer-decision rollback offer-decision-service <REVISION_NUMBER>
```

### Option 2: Revert the Git Commit

```bash
# Identify the bad commit
git log --oneline -5

# Create a revert commit
git revert <COMMIT_SHA>
git push origin main
```

This triggers the CI/CD pipeline, which builds and deploys the reverted image.

### Option 3: Force a Known-Good Image

```bash
# Update the deployment image directly (emergency only)
kubectl -n offer-decision set image \
  deployment/offer-decision-service \
  offer-decision-service=<ECR_URL>:<KNOWN_GOOD_TAG>
```

> **Note:** Manual image overrides will be replaced on the next Helm deploy.

---

## Troubleshooting Common Issues

### 1. Backend Returns 500 Errors

**Symptoms:** API calls to `/api/v1/offer` return HTTP 500.

**Steps:**
1. Check application logs:
   ```bash
   kubectl -n offer-decision logs deploy/offer-decision-service --tail=100
   ```
2. Look for Python tracebacks — common causes:
   - Missing or invalid `OPENAI_API_KEY` (AI explanation fails gracefully, but check logs)
   - Invalid request payload (Pydantic validation error)
3. Verify the health endpoint still responds:
   ```bash
   kubectl -n offer-decision exec deploy/offer-decision-service -- \
     curl -s http://localhost:8000/healthz
   ```

### 2. Pods Stuck in CrashLoopBackOff

**Steps:**
1. Describe the pod for events:
   ```bash
   kubectl -n offer-decision describe pod -l app=offer-decision-service
   ```
2. Check previous container logs:
   ```bash
   kubectl -n offer-decision logs deploy/offer-decision-service --previous
   ```
3. Common causes:
   - Port conflict (another process on 8000)
   - Missing environment variable causing startup crash
   - OOMKilled — increase `resources.limits.memory` in Helm values

### 3. Image Pull Errors (ErrImagePull / ImagePullBackOff)

**Steps:**
1. Verify the image exists in ECR:
   ```bash
   aws ecr describe-images \
     --repository-name offer-decision-service \
     --query 'imageDetails[*].imageTags' --output table
   ```
2. Verify IRSA is correctly configured — the service account must have `ecr:BatchGetImage` permission.
3. Check that the ECR repository is in the same region as the EKS cluster.

### 4. Frontend Cannot Reach Backend

**Symptoms:** UI shows network errors or blank offer results.

**Steps:**
1. Verify `NEXT_PUBLIC_API_URL` is set correctly in the frontend pod/ConfigMap.
2. Check that the backend Kubernetes Service is reachable:
   ```bash
   kubectl -n offer-decision get svc
   ```
3. Test connectivity from the frontend pod:
   ```bash
   kubectl -n offer-decision exec deploy/demo-ui -- \
     curl -s http://offer-decision-service:8000/healthz
   ```

### 5. CI/CD Pipeline Fails to Push Image

**Steps:**
1. Verify the GitHub Actions OIDC trust relationship:
   ```bash
   aws iam get-role --role-name subscription-offer-app-cicd \
     --query 'Role.AssumeRolePolicyDocument'
   ```
2. Confirm the repository name matches the OIDC `sub` condition.
3. Check ECR permissions on the CI/CD role:
   ```bash
   aws iam list-role-policies --role-name subscription-offer-app-cicd
   ```

### 6. Terraform State Lock / Conflict

**Steps:**
1. If using DynamoDB locking, check the lock table:
   ```bash
   aws dynamodb scan --table-name subscription-offer-app-tflock
   ```
2. Force-unlock if you're certain no other process is running:
   ```bash
   terraform force-unlock <LOCK_ID>
   ```
