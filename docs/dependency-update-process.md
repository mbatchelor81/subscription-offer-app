# Dependency & vulnerability update process

This document describes how vulnerability findings reach the team, who acts on
them, how fast, and how an exception is recorded.

## Where findings come from

| Surface | Tool | Job in `.github/workflows/security.yml` | Gate |
| --- | --- | --- | --- |
| Application code | CodeQL (`python`, `javascript`) | `codeql` | HIGH/CRITICAL (`security-severity >= 7.0`) |
| Backend dependencies | `pip-audit` | `backend-dependencies` | every advisory |
| Frontend dependencies | `npm audit --audit-level=high` | `frontend-dependencies` | HIGH/CRITICAL |
| Git history | Gitleaks (`fetch-depth: 0`) | `secrets` | every finding |
| Container images | Trivy, both `production` targets | `containers` | fixable HIGH/CRITICAL |
| Terraform + Helm | Checkov | `iac` | every failed check |
| Exception hygiene | `.security/scripts/security_gate.py --validate` | `allowlist` | any expired entry |

The workflow runs on every pull request, on pushes to `main` and `demo/**`, and
weekly (Mondays 06:00 UTC) so advisories published against unchanged code are
still caught. Dependabot (`.github/dependabot.yml`) opens weekly update PRs for
`pip`, `npm`, `docker` and `github-actions`; those PRs run the same gates.

Results are uploaded to GitHub code scanning (Security → Code scanning) for
every tool that emits SARIF: CodeQL, Gitleaks, Trivy and Checkov. Trivy uploads
*all* severities for visibility but only gates on findings that have a fix
available — an unfixable OS package CVE cannot be actioned by this repository
and must not silently block delivery. It is tracked instead through the base
image upgrade cadence below.

## Severity thresholds

| Severity | Definition | Behaviour |
| --- | --- | --- |
| CRITICAL | CVSS >= 9.0, or any leaked secret, or an exposed credential in IaC | Blocks the PR. Fix, revoke or roll back before merging. |
| HIGH | CVSS 7.0–8.9, or a failed Checkov/CodeQL security check | Blocks the PR. |
| MEDIUM | CVSS 4.0–6.9 | Reported, does not block. Handled through Dependabot PRs. |
| LOW | CVSS < 4.0 | Reported only. |

`pip-audit`, Gitleaks and Checkov findings do not carry a CVSS score, so every
finding they report is treated as blocking; the corresponding jobs gate on
`--fail-on ANY`.

## Who triages

| Area | Owner |
| --- | --- |
| Backend dependencies, backend image, CodeQL `python` | Backend service owner |
| Frontend dependencies, frontend image, CodeQL `javascript` | Frontend owner |
| Terraform, Helm, workflow configuration | Platform / infrastructure owner |
| Leaked secrets | Platform security, immediately, with the credential owner |

The author of the failing pull request triages first and pulls in the owner
above when the fix is not in their area. On the weekly scheduled run, the
platform owner on rotation triages whatever the run reports and files the
follow-up work.

## SLA

Measured from when the finding first appears in a scheduled run or a merged
commit (not from when a PR author first sees it — a blocked PR is fixed before
it merges).

| Severity | Remediated or allowlisted within |
| --- | --- |
| Leaked secret | Revoke immediately, rotate within 24 hours |
| CRITICAL | 7 days |
| HIGH | 14 days |
| MEDIUM | 30 days, or with the next Dependabot PR |
| LOW | Best effort |

Base images (`python:3.12-slim`, `node:22-alpine`) are refreshed at least
monthly by Dependabot so unfixable OS CVEs are picked up as soon as the
upstream distribution ships a patch.

## Triage steps

1. Reproduce locally with the same command the job runs — every gate is a
   plain CLI invocation plus `.security/scripts/security_gate.py`.
2. Confirm the finding is reachable in this application (is the vulnerable code
   path used? is the package a build-only dependency?).
3. Fix it. In order of preference:
   - upgrade the dependency or base image,
   - add a floor to `pyproject.toml` / an `overrides` entry in `package.json`
     when the vulnerable package is transitive,
   - remove the dependency,
   - harden the configuration (Helm/Terraform findings).
4. If it genuinely cannot be fixed in this repository, add an allowlist entry
   (below) and open a tracking issue for the real fix.

## Adding an allowlist entry

Exceptions live in `.security/allowlist.yaml`. One entry suppresses one finding
ID for one tool. Blanket suppressions — wildcards, whole rule families,
`--skip-check` on a framework, `soft_fail` on a job — are not allowed.

```yaml
allowlist:
  - id: CVE-2026-12345          # CVE / GHSA / PYSEC / Checkov ID / Gitleaks fingerprint
    tool: trivy                 # codeql | pip-audit | npm-audit | gitleaks | trivy | checkov
    scope: backend image — libfoo 1.2.3
    justification: >-
      Why shipping with this finding open is acceptable, and what compensating
      control exists.
    owner: platform-security    # accountable person or team
    review_by: 2026-10-31       # ISO date, at most 90 days out
```

Rules:

- All six fields are required; the gate refuses to parse an incomplete entry.
- `review_by` is at most 90 days out. After that date the entry stops
  suppressing the finding **and** the `allowlist` job fails, so a forgotten
  exception surfaces even when the underlying finding is dormant.
- Renewing an exception means re-reading the justification and re-dating it in
  a pull request — approval is the normal code review.
- A leaked secret is never allowlisted; it is revoked and rotated.

To check the file after editing:

```bash
pip install pyyaml
python .security/scripts/security_gate.py --validate
```

## Running the scans locally

```bash
# Backend dependencies
cd services/offer-decision-service && pip install ".[dev]"
pip-audit --format json --output pip-audit.json
python ../../.security/scripts/security_gate.py --report pip-audit.json \
  --format pip-audit --tool pip-audit --fail-on ANY

# Frontend dependencies
cd web/demo-ui && npm ci && npm audit --audit-level=high

# Secrets (full history)
gitleaks git . --redact --report-format sarif --report-path gitleaks.sarif

# Container images
docker build --target production -t backend:local services/offer-decision-service
trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed backend:local

# Terraform + Helm
checkov -d infra/terraform -d helm/offer-decision-service --framework terraform helm
```
