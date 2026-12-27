#!/usr/bin/env python3
"""Bounded, read-only DEV paper health evidence. No raw process output or secrets leave the VM."""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

ROOT = Path("/opt/poma")
HELPERS = Path("/usr/local/lib/poma-gateway-ops")
UNITS = ("ibgateway", "docker", "cron", "poma-gateway-watchdog.timer")
DIALOGS = frozenset((
    "upgrade_required", "account_locked_or_disabled", "credentials_rejected",
    "paper_disclaimer", "consent_or_disclaimer", "competing_session",
    "mobile_authentication_hint", "broker_maintenance", "network_or_broker_connection",
    "tls_or_certificate_error", "login_rejected_unspecified", "login_in_progress",
    "login_screen", "unclassified", "ocr_tools_missing", "insufficient_available_memory_for_ocr",
    "api_socket_open_verify_authenticated_readiness", "alternate_api_socket_open_verify_port_configuration",
))
FINDINGS = {
    "version_retired": r"(?:version|build).{0,80}(?:no longer supported|too old|out of date)|unsupported version",
    "credentials_rejected": r"Unrecognized Username or Password|invalid username or password",
    "second_factor": r"detected dialog entitled: Second Factor Authentication",
    "login_submitted": r"Click button: (?:Paper Log In|Log In|Live Log In)",
    "login_completed": r"Login has completed",
    "memory_error": r"OutOfMemoryError|Cannot allocate memory|unable to create native thread",
    "tls_error": r"SSLHandshakeException|PKIX path building failed|certificate expired",
    "network_error": r"UnknownHostException|SocketTimeoutException|ConnectException|connection timed out",
    "permission_error": r"Permission denied|AccessDeniedException",
    "disk_error": r"No space left on device",
}
AUTH = {"authenticated", "disabled", "unavailable", "configuration_error", "probe_error"}
AUDIT_CHECKS = {"handshake", "server_version", "account_identity", "server_time", "account_summary",
                "portfolio", "open_orders", "completed_orders", "executions", "still_connected"}
AUDIT_ERRORS = {"TimeoutError", "ConnectionRefusedError", "ConnectionError", "BrokerUnavailable",
                "RuntimeError", "AttributeError", "ValueError", "OSError", "missing_or_invalid_response"}
BROKER_HOSTS = ("ndc1.ibllc.com", "cdc1.ibllc.com", "zdc1.ibllc.com", "hdc1.ibllc.com", "sdc1.ibllc.com")


def run(args: list[str], seconds: int = 12) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=seconds, check=False)
        return p.returncode, p.stdout
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout or ""
        return -1, partial.decode(errors="replace") if isinstance(partial, bytes) else partial
    except OSError:
        return -1, ""


def safe_read(path: Path, cap: int = 262144) -> str:
    try:
        if not path.is_file() or path.is_symlink():
            return ""
        with path.open("rb") as f:
            f.seek(max(0, path.stat().st_size - cap))
            return f.read(cap).decode(errors="replace")
    except OSError:
        return ""


def paper_config(text: str) -> bool:
    lines = text.splitlines()
    return ([v for v in lines if v.startswith("TRADING_MODE=")] == ["TRADING_MODE=paper"]
            and [v for v in lines if v.startswith("ALLOW_LIVE_TRADING=")] == ["ALLOW_LIVE_TRADING=false"])


def builds() -> list[int]:
    return sorted({int(m.group(1)) for p in Path("/opt/ibgateway").glob("**/jars/*.jar")
                   if (m := re.fullmatch(r"(?:jts4launch|twslaunch)-(\d{4,5})\.jar", p.name)) and p.is_file()})


def active(unit: str) -> str:
    code, out = run(["systemctl", "is-active", unit])
    status = out.strip()
    known = {"active", "inactive", "failed", "activating", "deactivating", "unknown"}
    return status if status in known else "unavailable"


def tcp(host: str, port: int) -> bool:
    # nc owns the DNS/connection timeout too; no credentials or application data.
    return run(["nc", "-z", "-w", "4", host, str(port)], 8)[0] == 0


def auth_status() -> str:
    code, out = run(["/usr/local/bin/poma-gateway-auth-watchdog", "--check-only"], 210)
    if code == 75:
        return "busy"
    match = re.search(r"^Gateway watchdog verification: ([a-z_]+)$", out, re.M)
    status = match.group(1) if match else "probe_unavailable"
    if status not in AUTH or (status == "authenticated" and code != 0):
        return "probe_unavailable"
    return status


def audit_result(code: int, output: str) -> dict:
    results = {}
    for key, value in re.findall(r"^IBKR_RECOVERY_([A-Z_]+)=([^\n\r]+)$", output, re.M):
        key = key.lower()
        if key == "client" and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
            results[key] = value
        elif key in AUDIT_CHECKS:
            if value == "ok" or (value.startswith("failed:") and value[7:] in AUDIT_ERRORS):
                results[key] = value
            else:
                results[key] = "failed:unclassified"
    status = "complete" if code == 0 and all(results.get(k) == "ok" for k in AUDIT_CHECKS) else "failed"
    if not results and "Skipping:" in output:
        status = "busy"
    return {"status": status, "checks": results}


def broker_audit() -> dict:
    # Existing command serializes against the runtime lock, uses a reserved health
    # client ID, and reads account/order history without issuing orders.
    name = f"poma-dev-health-audit-{os.getpid()}"
    cmd = ["sudo", "-u", "poma", "docker", "compose", "--project-directory", str(ROOT),
           "--env-file", str(ROOT / ".compose.env"), "-f", str(ROOT / "docker-compose.vm.yml"),
           "run", "--rm", "--no-deps", "--name", name, "poma", "ibkr-recovery-probe"]
    try:
        code, out = run(cmd, 150)
        return audit_result(code, out)
    finally:
        # Docker may leave the uniquely named read-only container behind on timeout.
        run(["docker", "rm", "-f", name], 15)


def preview_result(code: int, output: str) -> dict:
    expected = {
        "auth": {"authenticated", "unverified"},
        "trading_preview": {"passed", "failed"},
        "market_data": {"passed", "failed", "inconclusive"},
        "realtime_entitlement": {"yes", "no"},
    }
    findings = {}
    for key, value in re.findall(r"^IBKR_CHECK_([A-Z_]+)=([a-z_]+)$", output, re.M):
        if value in expected.get(key.lower(), set()):
            findings[key.lower()] = value
    complete = (code == 0 and findings.get("auth") == "authenticated"
                and findings.get("trading_preview") == "passed"
                and findings.get("market_data") in {"passed", "inconclusive"})
    status = "busy" if code == 75 else "complete" if complete else "failed"
    # Fixed broker error codes only, not arbitrary broker error strings.
    codes = [code for code in ("10052", "10089", "354", "10167", "10197", "10141")
             if re.search(rf"\b{code}\b", output)]
    return {"status": status, "checks": findings, "known_error_codes": codes}


def readiness_preview() -> dict:
    name = f"poma-dev-health-preview-{os.getpid()}"
    # Reuse the host runtime flock so the non-executing what-if/quote canary
    # cannot overlap a scheduled trade or the watchdog's broker health client.
    cmd = ["sudo", "-u", "poma", "flock", "-n", "-E", "75", str(ROOT / "state/poma-runtime.lock"),
           "docker", "compose", "--project-directory", str(ROOT),
           "--env-file", str(ROOT / ".compose.env"), "-f", str(ROOT / "docker-compose.vm.yml"),
           "run", "--rm", "--no-deps", "--name", name, "poma", "ibkr-check"]
    try:
        code, out = run(cmd, 270)
        return preview_result(code, out)
    finally:
        run(["docker", "rm", "-f", name], 15)


def cron_counts() -> dict[str, int | None]:
    # Debian may expose identical spool through multiple names for one UID.
    try:
        uid = pwd.getpwnam("poma").pw_uid
        if uid == 0:
            return {"monitor": None, "reconcile": None}
        aliases = {p.pw_name for p in pwd.getpwall() if p.pw_uid == uid} | {"poma", pwd.getpwuid(uid).pw_name}
        counts = set()
        for user in sorted(aliases):
            code, out = run(["crontab", "-u", user, "-l"], 8)
            if code not in (0, 1):
                return {"monitor": None, "reconcile": None}
            lines = [s for s in out.splitlines() if "/opt/poma" in s and not s.lstrip().startswith("#")]
            counts.add((sum(bool(re.search(r"\bpoma monitor\b", s)) for s in lines),
                        sum(bool(re.search(r"\bpoma reconcile-orders\b", s)) for s in lines)))
        nonempty = counts - {(0, 0)}
        if len(nonempty) > 1:
            return {"monitor": None, "reconcile": None}
        monitor, reconcile = next(iter(nonempty), (0, 0))
        return {"monitor": monitor, "reconcile": reconcile}
    except (OSError, KeyError):
        return {"monitor": None, "reconcile": None}


def reconcile_health() -> dict:
    path = ROOT / "logs/poma-reconcile-cron.log"
    text = safe_read(path)
    statuses = re.findall(r"===== command end: status=(\d+)\b", text)
    try:
        age = max(0, round(time.time() - path.stat().st_mtime))
    except OSError:
        age = None
    return {"log_age_seconds": age, "recent_successes": statuses[-20:].count("0"),
            "recent_failures": sum(s != "0" for s in statuses[-20:]),
            "error_signatures": [name for name, pat in (
                ("connection_refused", r"ConnectionRefusedError|Connect call failed"),
                ("timeout", r"TimeoutError|timed out"),
                ("permission_error", r"PermissionError|Permission denied"),
                ("app_error", r"ModuleNotFoundError|ImportError|AttributeError"),
            ) if re.search(pat, text, re.I)]}


def numeric_file(path: Path) -> int | None:
    text = safe_read(path, 64).strip()
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 18 else None


def resources() -> dict:
    mem = re.search(r"^MemAvailable:\s+(\d+)\s+kB", safe_read(Path("/proc/meminfo")), re.M)
    cg = Path("/sys/fs/cgroup/system.slice/ibgateway.service")
    events = dict(re.findall(r"^(oom|oom_kill|max) (\d+)$", safe_read(cg / "memory.events"), re.M))
    return {
        "available_memory_mib": int(mem.group(1)) // 1024 if mem else None,
        "disk_free_mib": shutil.disk_usage("/").free // 1048576,
        "load_average_1m": round(os.getloadavg()[0], 2),
        "gateway_cgroup_memory_bytes": numeric_file(cg / "memory.current"),
        "gateway_cgroup_limit_bytes": numeric_file(cg / "memory.max"),
        "gateway_cgroup_events": {k: int(v) for k, v in events.items()},
    }


def gateway_findings() -> dict:
    # Only the launch-private trace or latest IBC log; text stays onsite.
    logs = list(Path("/home/poma/ibc/logs").glob("*.txt")) + list(Path("/home/poma/ibc/logs").glob("*.log"))
    try:
        newest = max((p for p in logs if not p.is_symlink() and p.is_file()), key=lambda p: p.stat().st_mtime)
        log_age = max(0, round(time.time() - newest.stat().st_mtime))
        text = safe_read(newest)
    except (OSError, ValueError):
        text, log_age = "", None
    launch = Path("/home/poma/ibc/private-dialog-logs")
    try:
        started = (launch / "launch-started").stat().st_mtime_ns
        traces = [p for p in launch.iterdir() if p.is_file() and not p.is_symlink()
                  and p.name not in {"launch-started", "trace.ini", "trace-next-launch"}
                  and p.stat().st_mtime_ns >= started]
        if traces:
            text = "\n".join(safe_read(p) for p in sorted(traces, key=lambda p: p.stat().st_mtime_ns)[-3:])
    except OSError:
        pass
    version = safe_read(Path("/opt/ibc/version"), 64).strip()
    match = re.fullmatch(r"(?:IBC\s+)?(\d+\.\d+\.\d+)", version)
    return {"ibc_version": match.group(1) if match else None, "ibc_log_age_seconds": log_age,
            "log_findings": [k for k, p in FINDINGS.items() if re.search(p, text, re.I)]}


def dialog_category() -> str:
    code, out = run(["sudo", "-u", "poma", "python3", str(HELPERS / "diagnose_gateway_dialog.py")], 90)
    matches = re.findall(r"^GATEWAY_DIALOG_CATEGORY=([a-z_]+)$", out, re.M)
    return matches[-1] if matches and matches[-1] in DIALOGS else "unavailable"


def classify(checks: dict, minimum: int) -> tuple[str, str]:
    """Only a unique, demonstrably obsolete build in an unavailable paper session is auto-repairable."""
    if not checks.get("paper_guard"):
        return "unsafe_configuration", "Verify DEV host and exact paper/non-live runtime settings."
    auth = checks.get("authentication")
    if auth == "busy":
        return "busy", "Defer while a serialized application or maintenance command is running."
    if auth == "authenticated":
        if any(checks.get(k, {}).get("status") == "busy" for k in ("broker_audit", "readiness_preview")):
            return "busy", "Authenticated, but a broker API check was deferred due to an active runtime command."
        if (checks.get("broker_audit", {}).get("status") == "complete"
                and checks.get("readiness_preview", {}).get("status") == "complete"
                and all(checks.get("units", {}).get(unit) == "active" for unit in UNITS)
                and checks.get("cron") == {"monitor": 1, "reconcile": 1}
                and checks.get("reconcile", {}).get("log_age_seconds") is not None
                and checks["reconcile"]["log_age_seconds"] <= 600
                and checks["reconcile"]["recent_successes"] > 0
                and checks["reconcile"]["recent_failures"] == 0
                and len(checks.get("builds", [])) == 1 and checks["builds"][0] >= minimum
                and checks.get("api_ports", {}).get("7497") is True):
            return "healthy", "No repair necessary; authenticated and recent reconciliation healthy."
        return "authenticated_but_degraded", (
            "Inspect preview, read-only audit, scheduler, reconciliation, version and services without restarting."
        )
    build = checks.get("builds", [])
    if (len(build) == 1 and build[0] < minimum and auth == "unavailable"
            and checks.get("api_ports", {}).get("7497") is False
            and checks.get("units", {}).get("docker") == "active"
            and checks.get("units", {}).get("poma-gateway-watchdog.timer") == "active"
            and checks.get("resources", {}).get("disk_free_mib", 0) >= 2048
            and any(checks.get("network", {}).values())
            and checks.get("dialog") not in {
                "account_locked_or_disabled", "credentials_rejected", "competing_session",
                "mobile_authentication_hint", "paper_disclaimer", "consent_or_disclaimer",
            }):
        return "repairable_obsolete_gateway", (
            "Run existing DEV configure-paper once: verified vendor upgrade, auth and readiness gates."
        )
    if (checks.get("dialog") == "upgrade_required"
            or "version_retired" in checks.get("gateway", {}).get("log_findings", [])):
        return "vendor_upgrade_required", (
            "Vendor rejected this build; update the approved build policy and verify client compatibility in CI."
        )
    if auth in {"probe_error", "configuration_error", "disabled", "probe_unavailable"}:
        return "application_or_configuration", "Investigate app/Docker/configuration; do not restart Gateway blindly."
    return "broker_auth_unavailable", (
        "Inspect dialog, network, IBC, resource and state evidence; no blind login retries or 2FA bypass."
    )


def collect(minimum: int) -> dict:
    checks: dict = {"paper_guard": socket.gethostname().split(".")[0] == "poma-dev-free-tier"
                    and paper_config(safe_read(ROOT / ".env"))}
    # Fail closed before inspecting private files or starting any broker probe.
    if not checks["paper_guard"]:
        status, action = classify(checks, minimum)
        return {"status": status, "next_action": action, "checks": checks, "minimum_gateway_build": minimum}
    # Independent checks cannot hide each other when one subsystem fails.
    tasks = {
        "units": lambda: {u: active(u) for u in UNITS},
        "builds": builds, "cron": cron_counts, "reconcile": reconcile_health,
        "resources": resources, "gateway": gateway_findings,
        "api_ports": lambda: {str(p): tcp("127.0.0.1", p) for p in (7497, 4001, 4002)},
        "network": lambda: {h: tcp(h, 4001) for h in BROKER_HOSTS},
        "clock_synchronized": lambda: (
            run(["timedatectl", "show", "--property=NTPSynchronized", "--value"])[1].strip() == "yes"
        ),
    }
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        futures = {k: pool.submit(fn) for k, fn in tasks.items()}
        for key, future in futures.items():
            try:
                checks[key] = future.result()
            except Exception:
                checks[key] = None
    # Ensure invalid/missing evidence cannot authorize a repair.
    for key in ("units", "cron", "reconcile", "resources", "gateway", "api_ports", "network"):
        checks[key] = checks[key] or {}
    checks["builds"] = checks["builds"] or []
    checks["authentication"] = auth_status()
    if checks["authentication"] != "authenticated" and checks["api_ports"].get("7497") is False:
        checks["dialog"] = dialog_category()
    if checks["authentication"] == "authenticated" and checks["api_ports"].get("7497") is True:
        checks["broker_audit"] = broker_audit()
        checks["readiness_preview"] = readiness_preview()
    status, action = classify(checks, minimum)
    return {"status": status, "next_action": action, "checks": checks, "minimum_gateway_build": minimum}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minimum", type=int, required=True)
    args = parser.parse_args()
    try:
        payload = collect(args.minimum)
    except Exception:
        payload = {
            "status": "collector_error", "next_action": "Inspect the health collection step; no repair authorized.",
            "checks": {},
        }
    # This runs on the Ubuntu 22.04 VM's system Python 3.10, not the app container.
    collected_at = dt.datetime.now(dt.timezone.utc).isoformat()  # noqa: UP017
    payload.update(schema_version=1, collected_at=collected_at)
    print(json.dumps(payload, sort_keys=True))


if __name__ == "__main__":
    main()
