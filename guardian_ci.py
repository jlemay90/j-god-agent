"""Read-only GitHub Actions CI health diagnosis for J Command Guardian v0.1.

This module never writes to GitHub, the Hub, or any production system.
It uses only Python's standard library and GitHub's read-only workflow-runs API.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

WORKFLOW = "ci.yml"
MAX_API_BYTES = 2_000_000
MAX_STALE_HOURS = 168
MAX_RUNNING_HOURS = 4
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")


def _utc(value):
    if not isinstance(value, str):
        raise ValueError("Timestamp must be a string")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _report(status, reason, now, run=None, age_hours=None, repo=None):
    run_id = run.get("id") if isinstance(run, dict) else None
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
        run_id = None
    return {
        "guardian_version": "0.1",
        "status": status,
        "reason": reason,
        "checked_at": now.isoformat(),
        "workflow": WORKFLOW,
        "run_id": run_id,
        "run_url": (
            f"https://github.com/{repo}/actions/runs/{run_id}"
            if repo and REPO_RE.fullmatch(repo) and run_id else None
        ),
        "run_status": run.get("status") if isinstance(run, dict) else None,
        "run_conclusion": run.get("conclusion") if isinstance(run, dict) else None,
        "age_hours": round(age_hours, 2) if age_hours is not None else None,
    }


def evaluate_runs(payload, now=None, stale_hours=MAX_STALE_HOURS,
                  running_hours=MAX_RUNNING_HOURS, repo=None):
    """Evaluate the *latest created* CI run; absence is unknown, not healthy.

    Only a run with conclusion=success establishes a green check. A completed
    failure is actionable. An old successful run means stale *evidence*, not
    proof that a production service is down.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(timezone.utc)
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        return _report("UNKNOWN", "INVALID_API_RESPONSE", now, repo=repo)

    valid = []
    for run in payload["workflow_runs"]:
        if not isinstance(run, dict):
            continue
        try:
            created = _utc(run.get("created_at"))
        except (TypeError, ValueError, OverflowError):
            continue
        valid.append((created, run))

    if not valid:
        return _report("UNKNOWN", "NO_VALID_CI_RUNS", now, repo=repo)

    created, run = max(valid, key=lambda item: item[0])
    age = (now - created).total_seconds() / 3600
    if age < -5 / 60:
        return _report("UNKNOWN", "CLOCK_SKEW", now, run, repo=repo)
    age = max(0, age)
    state = run.get("status")
    conclusion = run.get("conclusion")

    if state == "completed":
        if conclusion == "success":
            if age > stale_hours:
                return _report("STALE", "CI_EVIDENCE_OLDER_THAN_THRESHOLD", now, run, age, repo)
            return _report("HEALTHY", "LATEST_CI_RUN_SUCCEEDED", now, run, age, repo)
        if conclusion in {"failure", "timed_out", "action_required"}:
            return _report("ATTENTION", "LATEST_CI_RUN_FAILED", now, run, age, repo)
        return _report("UNKNOWN", "LATEST_CI_RUN_NOT_DECISIVE", now, run, age, repo)

    if state in {"queued", "in_progress", "waiting", "requested", "pending"}:
        if age > running_hours:
            return _report("ATTENTION", "CI_RUN_MAY_BE_STALLED", now, run, age, repo)
        return _report("PENDING", "CI_RUN_IN_PROGRESS", now, run, age, repo)

    return _report("UNKNOWN", "UNRECOGNIZED_RUN_STATE", now, run, age, repo)


def fetch_ci_runs(repo, token):
    """Perform exactly one GET to the selected repository's CI workflow."""
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        raise ValueError("Invalid GitHub repository")
    if not token:
        raise ValueError("Missing read-only GitHub token")
    url = (
        f"https://api.github.com/repos/{repo}/actions/workflows/"
        f"{urllib.parse.quote(WORKFLOW, safe='')}/runs?per_page=20"
    )
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "j-command-guardian-ci-health/0.1",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=12) as response:
        body = response.read(MAX_API_BYTES + 1)
    if len(body) > MAX_API_BYTES:
        raise ValueError("API response exceeded size limit")
    return json.loads(body)


def write_summary(report):
    """Write a sanitized run receipt; never include tokens or API error bodies."""
    print(json.dumps(report, sort_keys=True))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("## J Command Guardian v0.1 — CI health\n\n")
        handle.write(f"- Result: **{report['status']}**\n")
        handle.write(f"- Evidence: {report['reason']}\n")
        handle.write(f"- Checked: {report['checked_at']}\n")
        if report.get("run_url"):
            handle.write(f"- CI run: {report['run_url']}\n")
        handle.write("\nThis is a GitHub CI check, not a live Hub/Zeus health test.\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    token = os.environ.get("GITHUB_TOKEN", "")
    try:
        runs = fetch_ci_runs(args.repo, token)
        report = evaluate_runs(runs, now=now, repo=args.repo)
    except urllib.error.HTTPError as exc:
        report = _report("UNKNOWN", f"GITHUB_HTTP_{exc.code}", now)
    except (urllib.error.URLError, TimeoutError, OSError):
        report = _report("UNKNOWN", "GITHUB_CONNECTION_UNAVAILABLE", now)
    except (ValueError, json.JSONDecodeError):
        report = _report("UNKNOWN", "GITHUB_DATA_UNAVAILABLE_OR_INVALID", now)
    write_summary(report)
    # Only an evidenced failed or stalled CI run fails this diagnostic job.
    # STALE and UNKNOWN are explicitly reported but do not imply system failure.
    return 1 if report["status"] == "ATTENTION" else 0


if __name__ == "__main__":
    raise SystemExit(main())
