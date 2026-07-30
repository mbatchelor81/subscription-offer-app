#!/usr/bin/env python3
"""Fail a security scan when it reports findings that are not allowlisted.

Reads a scanner report (SARIF, ``pip-audit --format json`` or
``npm audit --json``), drops findings covered by a non-expired entry in
``.security/allowlist.yaml`` and exits non-zero when anything is left.

Expired allowlist entries stop suppressing findings and are reported as
errors, so a stale exception always shows up as a failing job.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ALLOWLIST = REPO_ROOT / ".security" / "allowlist.yaml"
REQUIRED_FIELDS = ("id", "tool", "scope", "justification", "owner", "review_by")
SEVERITY_ORDER = ["LOW", "MEDIUM", "HIGH", "CRITICAL"]
KNOWN_TOOLS = ("codeql", "pip-audit", "npm-audit", "gitleaks", "trivy", "checkov")


@dataclass(frozen=True)
class Finding:
    ids: frozenset[str]
    severity: str
    location: str
    title: str

    @property
    def primary_id(self) -> str:
        # Prefer a human-recognisable advisory id (CVE/GHSA/PYSEC/CKV) over a
        # tool-internal numeric id.
        return sorted(self.ids, key=lambda value: (value.isdigit(), value))[0]


@dataclass
class Allowlist:
    entries: dict[str, dict[str, object]] = field(default_factory=dict)
    expired: list[dict[str, object]] = field(default_factory=list)

    def covers(self, finding: Finding) -> dict[str, object] | None:
        for identifier in finding.ids:
            entry = self.entries.get(identifier)
            if entry is not None:
                return entry
        return None


def load_allowlist(path: Path, tool: str | None, today: dt.date) -> Allowlist:
    allowlist = Allowlist()
    if not path.exists():
        return allowlist

    document = yaml.safe_load(path.read_text()) or {}
    entries = document.get("allowlist") or []
    if not isinstance(entries, list):
        raise SystemExit(f"{path}: 'allowlist' must be a list")

    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise SystemExit(f"{path}: entry #{index + 1} must be a mapping")
        missing = [key for key in REQUIRED_FIELDS if not entry.get(key)]
        if missing:
            raise SystemExit(
                f"{path}: entry #{index + 1} is missing required field(s): {', '.join(missing)}"
            )
        if entry["tool"] not in KNOWN_TOOLS:
            raise SystemExit(
                f"{path}: entry '{entry['id']}' has unknown tool '{entry['tool']}' "
                f"(expected one of {', '.join(KNOWN_TOOLS)})"
            )
        review_by = entry["review_by"]
        if not isinstance(review_by, dt.date):
            raise SystemExit(
                f"{path}: entry '{entry['id']}' has review_by '{review_by}', expected an ISO date"
            )
        if tool is not None and entry["tool"] != tool:
            continue
        if review_by < today:
            allowlist.expired.append(entry)
            continue
        allowlist.entries[str(entry["id"])] = entry

    return allowlist


def severity_from_sarif(rule: dict, result: dict) -> str:
    properties = rule.get("properties") or {}
    raw_score = properties.get("security-severity")
    if raw_score is not None:
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            score = None
        if score is not None:
            if score >= 9.0:
                return "CRITICAL"
            if score >= 7.0:
                return "HIGH"
            if score >= 4.0:
                return "MEDIUM"
            return "LOW"
    level = result.get("level") or (rule.get("defaultConfiguration") or {}).get("level")
    return {"error": "HIGH", "warning": "MEDIUM"}.get(level, "LOW")


def sarif_location(result: dict) -> str:
    for location in result.get("locations") or []:
        artifact = (location.get("physicalLocation") or {}).get("artifactLocation") or {}
        uri = artifact.get("uri")
        if uri:
            line = ((location.get("physicalLocation") or {}).get("region") or {}).get("startLine")
            return f"{uri}:{line}" if line else uri
    return "-"


def parse_sarif(payload: dict) -> list[Finding]:
    findings: list[Finding] = []
    for run in payload.get("runs") or []:
        driver = (run.get("tool") or {}).get("driver") or {}
        rules = {rule.get("id"): rule for rule in driver.get("rules") or []}
        for result in run.get("results") or []:
            rule_id = result.get("ruleId") or ""
            rule = rules.get(rule_id, {})
            ids = {rule_id} if rule_id else set()
            ids.update(str(value) for value in (result.get("partialFingerprints") or {}).values())
            message = ((result.get("message") or {}).get("text") or "").strip().splitlines()
            findings.append(
                Finding(
                    ids=frozenset(ids or {"UNKNOWN"}),
                    severity=severity_from_sarif(rule, result),
                    location=sarif_location(result),
                    title=message[0] if message else rule.get("name", rule_id),
                )
            )
    return findings


def parse_pip_audit(payload: dict) -> list[Finding]:
    findings: list[Finding] = []
    for dependency in payload.get("dependencies") or []:
        for vulnerability in dependency.get("vulns") or []:
            ids = {vulnerability["id"], *(vulnerability.get("aliases") or [])}
            fixes = ", ".join(vulnerability.get("fix_versions") or []) or "no fix available"
            findings.append(
                Finding(
                    ids=frozenset(ids),
                    # pip-audit reports no severity; every advisory is actionable.
                    severity="HIGH",
                    location=f"{dependency['name']}=={dependency.get('version', '?')}",
                    title=f"fix: {fixes}",
                )
            )
    return findings


def parse_npm_audit(payload: dict) -> list[Finding]:
    findings: list[Finding] = []
    for name, advisory in (payload.get("vulnerabilities") or {}).items():
        ids: set[str] = set()
        titles: list[str] = []
        for via in advisory.get("via") or []:
            if not isinstance(via, dict):
                continue
            if via.get("source") is not None:
                ids.add(str(via["source"]))
            url = via.get("url") or ""
            if "GHSA-" in url:
                ids.add(url.rsplit("/", 1)[-1])
            if via.get("title"):
                titles.append(via["title"])
        findings.append(
            Finding(
                ids=frozenset(ids or {name}),
                severity=str(advisory.get("severity", "low")).upper(),
                location=f"{name}@{advisory.get('range', '?')}",
                title=titles[0] if titles else name,
            )
        )
    return findings


def load_findings(report: Path, report_format: str) -> list[Finding]:
    payload = json.loads(report.read_text() or "{}")
    if report_format == "sarif":
        return parse_sarif(payload)
    if report_format == "pip-audit":
        return parse_pip_audit(payload)
    if report_format == "npm-audit":
        return parse_npm_audit(payload)
    raise SystemExit(f"unsupported report format: {report_format}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="scanner report to gate on")
    parser.add_argument("--format", dest="report_format",
                        choices=["sarif", "pip-audit", "npm-audit"])
    parser.add_argument("--tool", choices=list(KNOWN_TOOLS))
    parser.add_argument("--validate", action="store_true",
                        help="only check the allowlist schema and review dates")
    parser.add_argument("--fail-on", default="HIGH", choices=[*SEVERITY_ORDER, "ANY"],
                        help="lowest severity that fails the job (ANY = every finding)")
    parser.add_argument("--allowlist", type=Path, default=DEFAULT_ALLOWLIST)
    args = parser.parse_args()

    today = dt.date.today()

    if args.validate:
        allowlist = load_allowlist(args.allowlist, None, today)
        print(f"allowlist: {len(allowlist.entries)} active entry(ies), "
              f"{len(allowlist.expired)} expired")
        for entry in allowlist.expired:
            print(f"  EXPIRED {entry['id']} ({entry['tool']}) review_by {entry['review_by']}, "
                  f"owner {entry['owner']}", file=sys.stderr)
        return 1 if allowlist.expired else 0

    if not (args.report and args.report_format and args.tool):
        parser.error("--report, --format and --tool are required unless --validate is given")

    allowlist = load_allowlist(args.allowlist, args.tool, today)

    if not args.report.exists():
        print(f"{args.tool}: report {args.report} not found", file=sys.stderr)
        return 1

    threshold = 0 if args.fail_on == "ANY" else SEVERITY_ORDER.index(args.fail_on)
    findings = [
        finding
        for finding in load_findings(args.report, args.report_format)
        if finding.severity in SEVERITY_ORDER
        and SEVERITY_ORDER.index(finding.severity) >= threshold
    ]

    blocking: list[Finding] = []
    suppressed: list[tuple[Finding, dict[str, object]]] = []
    for finding in findings:
        entry = allowlist.covers(finding)
        if entry is None:
            blocking.append(finding)
        else:
            suppressed.append((finding, entry))

    print(f"{args.tool}: {len(findings)} finding(s) at or above {args.fail_on}, "
          f"{len(suppressed)} allowlisted, {len(blocking)} blocking")

    for finding, entry in suppressed:
        print(f"  allowlisted  {finding.primary_id:<24} {finding.location} "
              f"(owner {entry['owner']}, review by {entry['review_by']})")
    for finding in sorted(blocking, key=lambda item: item.severity, reverse=True):
        print(f"  {finding.severity:<8} {finding.primary_id:<24} {finding.location}  {finding.title}")

    for entry in allowlist.expired:
        print(f"  EXPIRED allowlist entry {entry['id']} (review_by {entry['review_by']}, "
              f"owner {entry['owner']}) — renew it or fix the finding", file=sys.stderr)

    if blocking or allowlist.expired:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
