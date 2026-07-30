# Runbook — Offer Decision Service

## Table of Contents

- [Health Check Endpoints](#health-check-endpoints)
- [Key Configuration Values](#key-configuration-values)
- [Observability](#observability)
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
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `.env` / Helm `otel.endpoint` | OTLP gRPC collector URL. Unset ⇒ tracing is a no-op |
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
- `otel.endpoint` — OTLP collector URL (empty by default; only rendered when set)
- `metrics.enabled` / `metrics.port` / `metrics.path` — Prometheus scrape annotations

---

## Observability

The service ships three signals out of the box (see
`services/offer-decision-service/app/observability.py`):

| Signal | Implementation | Where it goes |
|--------|----------------|---------------|
| Logs | `structlog` JSON to stdout, enriched with `request_id`, `trace_id`, `span_id` | Container stdout → cluster log pipeline |
| Traces | OpenTelemetry SDK + OTLP/gRPC exporter, FastAPI auto-instrumentation | Collector at `OTEL_EXPORTER_OTLP_ENDPOINT` |
| Metrics | `prometheus-fastapi-instrumentator` | `GET /metrics` (Prometheus text format) |

### Point the service at a collector

Tracing is a **no-op until an endpoint is configured** — the exporter is only
attached when `OTEL_EXPORTER_OTLP_ENDPOINT` is non-empty.

```bash
# Kubernetes / Helm
helm -n offer-decision upgrade --install offer-decision-service \
  helm/offer-decision-service \
  --set otel.endpoint=http://otel-collector.observability.svc.cluster.local:4317

# Local
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
```

Verify the env var landed in the pod:

```bash
kubectl -n offer-decision get deploy offer-decision-service \
  -o jsonpath='{.spec.template.spec.containers[0].env}' | jq .
```

The exporter uses **gRPC on port 4317** with `insecure=True`, so the endpoint
must be a plaintext OTLP/gRPC receiver (not the 4318 HTTP port). If the
collector is unreachable the app keeps serving traffic and logs
`Transient error StatusCode.UNAVAILABLE ... retrying`.

### What to scrape

`metrics.enabled=true` (the default) puts these annotations on the pod template,
which is what an annotation-based Prometheus scrape config keys off:

```yaml
prometheus.io/scrape: "true"
prometheus.io/port: "8000"
prometheus.io/path: "/metrics"
```

Disable with `--set metrics.enabled=false`. If you run the Prometheus Operator
instead, point a `ServiceMonitor` at the `http` port and path `/metrics`.

Metric families actually emitted (confirmed from a live `/metrics` dump):

| Metric | Type | Labels | Use |
|--------|------|--------|-----|
| `http_requests_total` | counter | `handler`, `method`, `status` | Traffic and error rate. `status` is the raw code (e.g. `422`), not a class |
| `http_request_duration_seconds_bucket` | histogram | `handler`, `method`, `le` | Per-endpoint latency. **Only 0.1 / 0.5 / 1 / +Inf buckets**, so any quantile derived from it saturates at 1s |
| `http_request_duration_highr_seconds_bucket` | histogram | `le` | Fine-grained global latency percentiles (no handler label) |
| `http_requests_inprogress` | gauge | `handler`, `method` | In-flight requests |
| `http_request_size_bytes`, `http_response_size_bytes` | summary | `handler` | Payload sizes |

`/metrics` itself is excluded from instrumentation, and untemplated (404) paths
are ignored so scanners cannot explode label cardinality.

Quick local check:

```bash
curl -s http://localhost:8000/metrics | grep '^http_requests_total'
```

### Import the Grafana dashboard

`infra/grafana/offer-decision-service.json` covers request rate, p50/p95/p99
latency, 4xx/5xx error ratio, in-flight requests, and a per-endpoint table.

1. Grafana → **Dashboards → New → Import**.
2. Upload the JSON file (or paste its contents) and click **Load**.
3. Pick the Prometheus data source when prompted (the dashboard exposes a
   `datasource` variable, so nothing is hard-coded).
4. Select the scrape `job` in the `Job` variable at the top.

Provisioning it instead of importing by hand:

```yaml
# grafana provisioning: /etc/grafana/provisioning/dashboards/offer.yaml
apiVersion: 1
providers:
  - name: offer-decision-service
    folder: Services
    type: file
    options:
      path: /var/lib/grafana/dashboards
```

```bash
kubectl -n monitoring create configmap offer-decision-dashboard \
  --from-file=infra/grafana/offer-decision-service.json
```

### Alerts

Rules live in `infra/prometheus/alerts.yaml` (validated with
`promtool check rules`). Load them via `rule_files:` in `prometheus.yml`, or as
a `PrometheusRule` if you use the Operator.

| Alert | Fires when | What it means | First response |
|-------|-----------|---------------|----------------|
| `OfferDecisionServiceHigh5xxRate` | >5% of responses are 5xx for 5m | The API is failing for real users — usually an unhandled exception in the offer path or a dependency error | `kubectl logs deploy/offer-decision-service --tail=200` and grep for tracebacks; grab a `request_id`/`trace_id` from the JSON log and follow the trace. Roll back (see [rollback](#how-to-roll-back-a-deployment)) if it started at a deploy |
| `OfferDecisionServiceOfferLatencyP95High` | p95 on `POST /api/v1/offer` >500ms for 10m | Offer decisioning is slow. Policy evaluation is in-memory, so the usual culprit is the OpenAI explanation call or CPU throttling | Check whether `OPENAI_API_KEY` is set and OpenAI is degraded; compare with `http_requests_inprogress` (queueing) and pod CPU vs `resources.limits.cpu`. Scale out via `replicaCount`/HPA if load-driven |
| `OfferDecisionServicePodCrashLooping` | >3 container restarts in 15m | Pod cannot stay up — bad config, missing secret, or OOMKill | `kubectl describe pod -l app=offer-decision-service` for the exit reason, then `kubectl logs --previous`. See [CrashLoopBackOff](#2-pods-stuck-in-crashloopbackoff) |
| `OfferDecisionServiceTargetDown` | `up == 0` for 5m | Prometheus can't scrape the pod — the service may be down, or just unmonitored (annotations removed, port changed) | Confirm pods are `Running` and `/healthz` answers; verify the scrape annotations are still present (`kubectl get pod -o jsonpath='{.items[*].metadata.annotations}'`) and that `metrics.enabled` is `true` |

> **Threshold note:** `OfferDecisionServiceOfferLatencyP95High` uses
> `http_request_duration_seconds_bucket`, whose largest finite bucket is 1s.
> `histogram_quantile` therefore cannot report a p95 above 1s — the 500ms
> threshold sits inside the usable range. Add more buckets in
> `observability.py` before raising it.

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

### 6. No Metrics in Prometheus / Grafana

**Symptoms:** Dashboard panels are empty; `up` has no series for the service.

**Steps:**
1. Confirm the scrape annotations rendered:
   ```bash
   helm -n offer-decision get manifest offer-decision-service | grep prometheus.io
   ```
   Nothing? The release was deployed with `metrics.enabled=false`.
2. Confirm the endpoint answers from inside the pod:
   ```bash
   kubectl -n offer-decision exec deploy/offer-decision-service -- \
     curl -s http://localhost:8000/metrics | head
   ```
3. Check the target's state in Prometheus (`Status → Targets`) for scrape errors.

### 7. Traces Are Missing

**Steps:**
1. `OTEL_EXPORTER_OTLP_ENDPOINT` unset ⇒ tracing is intentionally a no-op. Set
   `otel.endpoint` in Helm values.
2. Check the pod logs for `Transient error StatusCode.UNAVAILABLE` — that means
   the endpoint is set but the collector is unreachable (wrong port: OTLP/gRPC
   is 4317, not 4318; or a NetworkPolicy is blocking egress).
3. Logs carry `trace_id`/`span_id`, so a log line with a non-empty `trace_id`
   confirms spans are being created even when export fails.

### 8. Terraform State Lock / Conflict

**Steps:**
1. If using DynamoDB locking, check the lock table:
   ```bash
   aws dynamodb scan --table-name subscription-offer-app-tflock
   ```
2. Force-unlock if you're certain no other process is running:
   ```bash
   terraform force-unlock <LOCK_ID>
   ```
