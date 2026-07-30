# Runbook — Offer Decision Service

## Table of Contents

- [Health Check Endpoints](#health-check-endpoints)
- [Key Configuration Values](#key-configuration-values)
- [AI Explanation Layer — Degradation & Kill Switch](#ai-explanation-layer--degradation--kill-switch)
- [Rotating `OPENAI_API_KEY`](#rotating-openai_api_key)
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
| `AI_EXPLAIN_ENABLED` | `.env` / ConfigMap | Kill switch — `false` bypasses OpenAI entirely (default `true`) |
| `AI_EXPLAIN_TIMEOUT_SECONDS` | `.env` / ConfigMap | Per-attempt OpenAI timeout (default `3`) |
| `AI_EXPLAIN_MAX_RETRIES` | `.env` / ConfigMap | Retries after the first attempt, retryable errors only (default `1`) |
| `AI_EXPLAIN_BACKOFF_BASE_SECONDS` | `.env` / ConfigMap | Full-jitter backoff base (default `0.2`) |
| `AI_EXPLAIN_BACKOFF_MAX_SECONDS` | `.env` / ConfigMap | Backoff ceiling (default `1`) |
| `AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD` | `.env` / ConfigMap | Consecutive failures before the circuit opens (default `5`) |
| `AI_EXPLAIN_BREAKER_COOLDOWN_SECONDS` | `.env` / ConfigMap | Open-circuit cooldown before a half-open probe (default `30`) |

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

## AI Explanation Layer — Degradation & Kill Switch

The offer name, discount, and `explanation` are **always** produced by the
deterministic policy engine (`app/policy.py`). OpenAI only ever populates the
separate `ai_explanation` field. Any AI failure — kill switch, missing key,
timeout, API error, malformed response, open circuit — degrades to
`ai_explanation: null`; the offer itself is unaffected and the request never
fails because of OpenAI.

### Turning AI off during an OpenAI incident

```bash
# Fastest path: flip the kill switch and restart the pods
helm -n offer-decision upgrade offer-decision-service ./helm/offer-decision-service \
  --reuse-values --set config.AI_EXPLAIN_ENABLED="false"

# Verify: ai_explanation should come back null, offer unchanged
kubectl -n offer-decision exec deploy/offer-decision-service -- \
  curl -s -XPOST http://localhost:8000/api/v1/offer \
  -H 'Content-Type: application/json' \
  -d '{"subscriber_id":"CHK-1","tenure_months":36,"avg_monthly_spend":120,"churn_risk":0.85,"current_plan":"Basic"}'
```

Re-enable with `--set config.AI_EXPLAIN_ENABLED="true"` once the provider recovers.

### Metrics to watch (`/metrics`)

| Metric | Meaning |
|--------|---------|
| `ai_explanation_calls_total{result,reason}` | Attempts by outcome (`success`/`failure`) and reason |
| `ai_explanation_latency_seconds{outcome}` | Per-attempt OpenAI latency histogram |
| `ai_explanation_fallbacks_total{reason}` | Requests served with the deterministic explanation |
| `ai_explanation_circuit_breaker_state` | `0` closed, `1` half-open, `2` open |

A sustained `ai_explanation_circuit_breaker_state == 2` means the breaker is
short-circuiting OpenAI: offers are still correct and fast, only the polished
wording is missing. Log events to grep for: `ai_explain_call_failed`,
`ai_explain_circuit_state_changed`, `ai_explain_circuit_open`,
`ai_explain_disabled`, `ai_explain_no_api_key`.

---

## Rotating `OPENAI_API_KEY`

The key is **only** read from the process environment (`os.getenv` in
`app/ai_explain.py`) and is never written to logs, error responses, traces, or
metric labels. It is injected from the Kubernetes Secret
`offer-decision-service-secrets` (key `openai-api-key`), referenced by
`helm/offer-decision-service/values.yaml` under `secretRef`. There is no
config file, ConfigMap, or image layer that contains it.

**Rotation is zero-downtime**: the AI layer degrades gracefully, so a brief
window with an invalid key only removes `ai_explanation` from responses.

1. **Create the replacement key** in the OpenAI dashboard
   (*API keys → Create new secret key*). Scope it to the service's project and
   label it with the environment, e.g. `offer-decision-prod-YYYYMMDD`.

2. **Update the Kubernetes Secret** (do not commit the value anywhere):

   ```bash
   read -rs NEW_OPENAI_KEY   # paste the key; it is not echoed or shell-logged
   kubectl -n offer-decision create secret generic offer-decision-service-secrets \
     --from-literal=openai-api-key="$NEW_OPENAI_KEY" \
     --dry-run=client -o yaml | kubectl -n offer-decision apply -f -
   unset NEW_OPENAI_KEY
   ```

   If secrets are managed by external-secrets / AWS Secrets Manager, rotate the
   upstream secret instead and let the operator sync it:

   ```bash
   aws secretsmanager put-secret-value \
     --secret-id offer-decision-service/openai-api-key \
     --secret-string "$NEW_OPENAI_KEY"
   ```

3. **Roll the pods** so the new value is picked up (env vars are read at
   startup):

   ```bash
   kubectl -n offer-decision rollout restart deploy/offer-decision-service
   kubectl -n offer-decision rollout status deploy/offer-decision-service
   ```

4. **Verify** that AI explanations are flowing again — `ai_explanation` should
   be non-null and `ai_explanation_calls_total{result="success"}` should be
   increasing, with no `reason="auth_error"` failures:

   ```bash
   kubectl -n offer-decision exec deploy/offer-decision-service -- \
     curl -s http://localhost:8000/metrics | grep ai_explanation_calls_total
   ```

5. **Revoke the old key** in the OpenAI dashboard once step 4 is green.

6. **Rotate local `.env` files** used for demos (`OPENAI_API_KEY=` in `.env`,
   which is git-ignored) and confirm no key ever landed in git:

   ```bash
   git log -p -S 'sk-' -- . | head    # expect no matches
   ```

> **If a key is suspected leaked:** revoke it first in the OpenAI dashboard
> (that immediately makes it useless), then run steps 1–4. While the key is
> invalid the service keeps returning correct offers with `ai_explanation:
> null`; set `AI_EXPLAIN_ENABLED=false` if you want to stop the failing calls
> entirely in the meantime.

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
   - Missing or invalid `OPENAI_API_KEY` — this can never cause a 500; the AI
     layer degrades to the deterministic explanation (grep `ai_explain_call_failed`)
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
