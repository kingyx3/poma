# DEV broker resilience and incident runbook

## What automatically happens

- Existing systemd/Gateway watchdog continuously checks authenticated access, respects trading locks, rate-limits restarts and backs off during persistent outages.
- **DEV Broker Health and Incident Evidence** runs every six hours, after failed same-repository deployment/Gateway runs, and on demand. A six-hour schedule is best effort, not a guaranteed SLA; GitHub can delay or skip scheduled runs.
- The health job runs on the default branch using the DEV environment and the existing IAP/WIF deployment identity. It skips concurrent deployment and serializes with Gateway Ops.
- On scheduled runs only (or a manual run with `allow_repair=true`), a uniquely identified obsolete Gateway build, unauthenticated API, closed expected socket, accessible broker network, enough disk, active Docker/watchdog, and exact DEV paper/non-live configuration authorize **one** existing configure-paper repair. Never bypass account restrictions, mandatory mobile approval, disclaimers or concurrent session restrictions. A working authenticated session is never restarted by this workflow.
- The recovery workflow already pauses the schedule, verifies the vendor installer/build, checks the authenticated API and order-history read paths, and only then rearms the paper schedule. Failed repairs remain failures; the next scheduled health check is the earliest automatic retry.
- Unknown/newer-but-rejected builds are escalated rather than blindly installed. The report compares pinned and upstream-observed `ib_async` releases; changes to client compatibility or the minimum approved Gateway build need a reviewed PR and CI. A newly released version is not proof of broker compatibility.

## One-step incident response (GitHub Actions only)

1. Open **Actions → DEV Broker Health and Incident Evidence → Run workflow** on the default branch.
2. Leave `allow_repair` **false** for a safe diagnostic snapshot. Use true only to authorize the narrowly gated DEV paper repair.
3. When complete, download **poma-dev-health → poma-dev-health.json**. The run summary reports a category and next action; the artifact includes all collected checks, workflow stage results, exact commit and run link, the upstream failing run when applicable, and verified Telegram delivery status.
4. Give an authorized AI agent the run link and JSON plus repository access. Suggested prompt:

   > Diagnose this POMA DEV incident from the attached evidence and the linked workflow logs. Identify the first causal failure, inspect all other independent failing checks, and propose one tested PR that preserves paper/live separation, state durability, account authentication, and fail-closed scheduling. Do not place or modify orders or output secrets.

5. If the failure is a previously unknown modal, use existing **DEV Reconcile Diagnostics** with `inspect_gateway_dialog=true`. Only opt into the private saveable Telegram modal when needed; never upload a login screenshot or raw OCR text to GitHub.

## Evidence and interpretation

| Status | Meaning |
| --- | --- |
| healthy | Authenticated watchdog, complete non-executing what-if/quote readiness and read-only account/server/open-order/completed-order/execution API checks, one supported Gateway build, active services, expected cron jobs, and recent successful reconciliation. |
| busy | Deployment or serialized command owns the maintenance lock; defer rather than restart. |
| repairable_obsolete_gateway | Proven obsolete local build and no authenticated session; one existing paper recovery is authorized only by the schedule/manual opt-in. |
| vendor_upgrade_required | A vendor version dialog/log marker exists but automatic upgrade is not safely established. Review vendor/API compatibility and change the version policy. |
| authenticated_but_degraded | API authentication succeeded but an independent runtime, read-path, scheduler, or reconciliation check is unhealthy. Do not restart a working session blindly. |
| application_or_configuration | Docker, app, watchdog or settings failure; not evidence that restarting Gateway will help. |
| broker_auth_unavailable | Inspect fixed dialog category, current launch markers, broker connectivity, local socket and resource checks. |
| gha_or_iap_failure / collector_error | Runner, WIF, SSH, or diagnostic failure; the artifact includes the independent GHA stage outcomes. |
| unsafe_configuration | DEV hostname and exact paper-only guard failed; no broker probe or mutation. |

Every report is fixed-label evidence: no passwords, usernames, account identifiers, Telegram tokens, raw OCR, raw broker logs, or arbitrary process output. GitHub artifact retention is 14 days; use the authenticated repository run link rather than publishing it publicly. Evidence is point-in-time; a healthy canary cannot guarantee later session or broker availability. DEV and live are deliberately not coupled.
