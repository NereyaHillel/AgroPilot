"""Fail only on critical advisories in a `uv audit --output-format json` report.

uv audit exits non-zero on any advisory and its report carries no severity, so this
looks each advisory up in the GitHub Advisory Database. An advisory is critical when
its GHSA severity label is "critical" or any of its CVSS scores is 9.0 or above.

Exit codes: 0 no critical advisory, 1 at least one critical advisory,
2 the report or a lookup is unusable (we cannot prove the report is safe).

Usage: python3 uv_audit_gate.py REPORT.json
Set GITHUB_TOKEN to lift the API rate limit from 60 to 5000 requests per hour.
"""

import json
import os
import sys
import urllib.error
import urllib.request

CRITICAL_SCORE = 9.0
API = "https://api.github.com/advisories/"


class Unusable(Exception):
    pass


def ghsa_id(finding: dict) -> str | None:
    # uv lists the same advisory once per id (PYSEC-…, GHSA-…); the GHSA id groups them.
    for candidate in [finding["id"], *finding.get("aliases", [])]:
        if candidate.startswith("GHSA-"):
            return candidate
    return None


def lookup(ghsa: str) -> dict:
    request = urllib.request.Request(API + ghsa, headers={"Accept": "application/vnd.github+json"})
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        raise Unusable(f"lookup of {ghsa} failed: {error}") from None


def scores(advisory: dict) -> list[float]:
    found = [(advisory.get("cvss") or {}).get("score")]
    found += [(v or {}).get("score") for v in (advisory.get("cvss_severities") or {}).values()]
    return [s for s in found if s]  # GitHub sends 0.0 for "no score"


def main(path: str) -> int:
    try:
        with open(path) as f:
            report = json.load(f)
        findings = report["vulnerabilities"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"{path} is not a uv audit JSON report: {error}", file=sys.stderr)
        return 2

    advisories: dict[str, dict] = {}
    for finding in findings:
        ghsa = ghsa_id(finding)
        if ghsa is None:
            print(f"{finding['id']} has no GHSA id, so its severity is unknown; check it by hand", file=sys.stderr)
            return 2
        advisories.setdefault(ghsa, finding)

    critical = []
    for ghsa, finding in sorted(advisories.items()):
        try:
            advisory = lookup(ghsa)
        except Unusable as error:
            print(error, file=sys.stderr)
            return 2
        label = advisory.get("severity") or "unknown"
        best = max(scores(advisory), default=None)
        is_critical = label == "critical" or (best is not None and best >= CRITICAL_SCORE)
        dep = finding["dependency"]
        fixed = ", ".join(finding.get("fix_versions") or []) or "no fix"
        print(
            f"{'CRITICAL' if is_critical else 'ok      '}  {ghsa}  {label:<8} cvss={best}  "
            f"{dep['name']} {dep['version']} (fixed in {fixed})  {finding.get('summary', '')}"
        )
        if is_critical:
            critical.append(ghsa)

    for status in report.get("adverse_statuses") or []:
        print(f"note: adverse status {json.dumps(status)}")

    print(f"{len(advisories)} advisories, {len(critical)} critical")
    return 1 if critical else 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
