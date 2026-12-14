# J Command Guardian v0.1 — CI health (draft)

**Owner scope:** read-only GitHub Actions diagnostics, not autonomous production repairs.
**Implementation home:** this existing repository. No new task store, model agent, database, API subscription, Hub integration, or production deployment.

## What is implemented

- guardian_ci.py performs one read-only GET to the repository's GitHub Actions **ci.yml** workflow-runs endpoint using the workflow's short-lived, read-only GITHUB_TOKEN.
- It selects the newest created CI run and writes a machine-readable JSON receipt plus a GitHub Actions step summary with a link to the originating run.
- test_guardian_ci.py exercises synthetic success, failure, pending/stalled, old/unknown evidence, malformed input, clock skew, and HTTP-denied cases.
- .github/workflows/guardian-ci-health.yml runs those tests and the read-only diagnosis on the chosen PR, manual dispatch, and once daily (14:23 UTC, subject to GitHub scheduler delays).

## Status contract

| Status | Meaning | Workflow result |
| --- | --- | --- |
| HEALTHY | Latest CI run completed successfully and was created within 168 hours | Success |
| ATTENTION | Latest CI run failed/timed out/needs action, or has been queued/running for over 4 hours | Failure |
| PENDING | Latest CI run is recent but not completed | Success, reported as pending |
| STALE | Latest successful evidence is older than 168 hours; this does **not** prove an outage | Success, reported as stale |
| UNKNOWN | Missing, cancelled, malformed, unauthorized or unrecognized evidence | Success, reported as unknown |

Important: an old successful run can simply mean there were no recent changes. The script does not equate stale CI with a down service. A successful CI run is **not** proof of Hub/Zeus production health.

## Local, dependency-free regression test

    python -m unittest -v test_guardian_ci

To run the live read-only workflow check, the GitHub runner must supply GITHUB_REPOSITORY and a short-lived GITHUB_TOKEN with actions:read. Do not place real credentials in the repository, test fixtures, logs, or AI prompts.

## Deploy / activation boundary

This proposal is a **stacked draft PR on CI baseline PR #21**. Its base is the existing PR #21 branch, not main. Accept/merge the reviewed CI baseline first; only then review and merge this Guardian PR after independent review.

Do not configure additional secrets, change branch protection, merge, deploy, restart Zeus, or write Hub data as part of this draft. A scheduled GitHub workflow becomes active on the default branch **only after a separately authorized merge**.

## Acceptance criteria

1. Synthetic failure returns ATTENTION and a nonzero exit code; successful latest run returns HEALTHY.
2. Corrupt, absent or stale data never becomes a false HEALTHY state.
3. The full parent CI workflow and the new Guardian tests pass on the exact PR head.
4. Only the proposed Guardian files are changed; no real Hub reads, writes, deployments, or new paid API calls.
5. Reviewers can follow a report's run ID back to the originating Actions run.

## Limitations / next increment

GitHub workflow runs alone cannot confirm that the private J Command Hub, Telegram bot, or Replit service is responsive. No actual agent-versus-agent competition or self-repair is implemented yet. A future version can accept explicitly authorized, minimally scoped live health probes, with separate security review and a bounded synthetic repair tournament.
