#!/usr/bin/env python3
"""Classify the current DEV Gateway display without publishing its pixels or OCR text."""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import NamedTuple

# Only these fixed labels may leave the VM. Never emit OCR text, arbitrary window
# titles, credentials, screenshots, subprocess output or account identifiers.
DIALOG_PATTERNS = (
    ("upgrade_required", r"(?:update|upgrade) (?:is )?required|unsupported version|"
     r"(?:version|build).{0,40}(?:no longer supported|out of date|too old)|"
     r"(?:install|download|use) (?:the )?(?:latest|newer|current) version"),
    ("account_locked_or_disabled", r"account.{0,40}(?:locked|disabled|suspended|restricted)|"
     r"too many (?:login|attempts)"),
    ("credentials_rejected", r"(?:invalid|incorrect|wrong) (?:user\s*name|password|credentials)|"
     r"(?:username|password|credentials).{0,30}(?:incorrect|invalid|not recognized)"),
    ("paper_disclaimer", r"(?:paper trading|simulated trading).{0,80}(?:disclaimer|agreement|acknowledge)|"
     r"(?:disclaimer|agreement).{0,80}(?:paper trading|simulated trading)"),
    ("consent_or_disclaimer", r"(?:accept|agree to|acknowledge).{0,60}(?:disclaimer|agreement|terms and conditions)"),
    ("competing_session", r"(?:another|existing|competing|active).{0,40}(?:session|login)|"
     r"logged in (?:elsewhere|on another)|disconnect (?:the )?(?:other|existing) session"),
    ("mobile_authentication_hint", r"(?:approve|confirm|authenticate|notification).{0,60}(?:mobile|ibkr app|ib key)|"
     r"(?:mobile|ibkr app|ib key).{0,60}(?:approve|confirm|authenticate|notification)|"
     r"second[- ]factor authentication|two[- ]factor authentication|verification code"),
    ("broker_maintenance", r"(?:scheduled|system|server) maintenance|service (?:is )?temporarily unavailable"),
    ("network_or_broker_connection", r"(?:unable|failed) to (?:connect|reach)|"
     r"(?:cannot|can't|could not) (?:connect|reach)|"
     r"connection (?:failed|refused|timed out|lost)|network (?:error|unavailable)|"
     r"(?:server|connection) (?:is )?unreachable|check your (?:internet|network)|"
     r"no (?:internet|network|connection to (?:the )?server)|could not establish.{0,20}connection|"
     r"connection (?:to |with ).{0,40}(?:failed|unavailable|timed out)"),
    ("tls_or_certificate_error", r"(?:ssl|tls).{0,50}(?:error|failed|failure|exception)|"
     r"certificate.{0,40}(?:invalid|expired|error|untrusted)|secure connection.{0,40}(?:failed|error)"),
    ("login_rejected_unspecified", r"(?:login|log in|authentication|logon) (?:has )?"
     r"(?:failed|denied|rejected|timed out)|unable to (?:log in|login|authenticate)"),
    ("login_in_progress", r"authenticating|connecting to (?:server|ibkr)|logging in"),
    ("login_screen", r"paper log\s*in|live log\s*in|(?:user\s*name|password).{0,80}log\s*in"),
)
TRANSIENT_CATEGORIES = {"login_in_progress", "login_screen", "unclassified"}

# Labels are literal diagnostic concepts, not extracted words. No OCR text, numeric
# codes, user-entered data or arbitrary strings are printed, even for an unknown modal.
HINT_PATTERNS = (
    ("authentication", r"\b(?:authentication|authenticating|login|log in|logon)\b"),
    ("network", r"\b(?:network|internet|connect|connecting|connection|connectivity)\b"),
    ("server", r"\b(?:server|servers|host|service)\b"),
    ("tls", r"\b(?:ssl|tls|certificate|certificates|secure connection)\b"),
    ("timeout", r"\b(?:timeout|timed out|time out|retry|try again)\b"),
    ("failure", r"\b(?:error|failed|failure|exception|denied|unavailable|unable)\b"),
    ("version", r"\b(?:version|build|upgrade|update|outdated)\b"),
    ("credentials", r"\b(?:password|username|user name|credential|credentials)\b"),
    ("session", r"\b(?:session|sessions|logged in|logout|log out)\b"),
    ("account", r"\b(?:account|accounts|restricted|locked|disabled)\b"),
    ("approval", r"\b(?:approval|approve|mobile|verification|authenticate|security code|ib key)\b"),
    ("agreement", r"\b(?:disclaimer|agreement|acknowledge|accept|consent|terms)\b"),
    ("maintenance", r"\b(?:maintenance|system reset|temporarily)\b"),
    ("configuration", r"\b(?:configuration|settings|proxy|permission|permissions|api|port)\b"),
    ("paper", r"\b(?:paper|simulated)\b"),
    ("confirmation", r"\b(?:ok|cancel|continue|close|confirm|warning|message)\b"),
)


class DialogSample(NamedTuple):
    category: str
    hints: tuple[str, ...] = ()
    text_status: str = "not_read"


def summarize_ocr(ocr_text: str) -> DialogSample:
    normalized = " ".join(ocr_text.casefold().split())
    hints = tuple(label for label, pattern in HINT_PATTERNS if re.search(pattern, normalized))
    words = len(re.findall(r"\b[a-z]{2,}\b", normalized))
    status = "empty" if words == 0 else "sparse" if words < 5 else "readable"
    return DialogSample(classify_dialog(ocr_text), hints, status)


def installed_gateway_builds(root: Path = Path("/opt/ibgateway")) -> tuple[int, ...]:
    """Use vendor launcher JAR names, not the IBC synthetic directory label."""
    builds = set()
    for jars in root.glob("**/jars"):
        for jar in jars.glob("*.jar"):
            match = re.fullmatch(r"(?:jts4launch|twslaunch)-(\d{4,5})\.jar", jar.name)
            if match and jar.is_file():
                builds.add(int(match.group(1)))
    return tuple(sorted(builds))


def launcher_version_label(path: Path = Path("/opt/ibc/gatewaystart.sh")) -> str:
    try:
        match = re.search(r"(?m)^TWS_MAJOR_VRSN=(\d{4,5})\s*$", path.read_text(errors="replace"))
        return match.group(1) if match else "unknown"
    except OSError:
        return "unavailable"


def classify_dialog(ocr_text: str) -> str:
    normalized = " ".join(ocr_text.casefold().split())
    for category, pattern in DIALOG_PATTERNS:
        if re.search(pattern, normalized):
            return category
    return "unclassified"


def api_listening(port: int = 7497) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


def available_memory_mib() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def print_gateway_resource_status(root: Path = Path("/sys/fs/cgroup/system.slice/ibgateway.service")) -> None:
    # The systemd MemoryMax can be exhausted while host MemAvailable is positive.
    # Read numeric cgroup counters only; never dump process command lines or logs.
    for key, filename in (("memory_current_mib", "memory.current"), ("memory_limit_mib", "memory.max")):
        try:
            value = (root / filename).read_text().strip()
            status = "unlimited" if value == "max" else "unknown"
            if value.isdigit():
                status = str(int(value) // (1024 * 1024))
        except OSError:
            status = "unknown"
        print(f"gateway_cgroup_{key}={status}", flush=True)
    try:
        counters = dict(line.split() for line in (root / "memory.events").read_text().splitlines())
    except (OSError, ValueError):
        counters = {}
    for event in ("oom", "oom_kill", "max"):
        value = counters.get(event, "")
        print(f"gateway_cgroup_{event}={'unknown' if not value.isdigit() else value}", flush=True)


def print_gateway_java_status(proc_root: Path = Path("/proc")) -> None:
    """Count actual Gateway JVMs and service membership, not shell wrappers.

    Useful if a service appears healthy while an orphaned Gateway is displaying
    a dialog. Never emit PIDs, args, paths, broker endpoints, or account data.
    """
    try:
        candidates = list(proc_root.iterdir())
    except OSError:
        print("gateway_java_process_count=unknown", flush=True)
        return
    count = in_service = outside_service = unknown_service = rss_kib = known_rss = 0
    for candidate in candidates:
        if not candidate.name.isdigit():
            continue
        try:
            args = (candidate / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"ibcalpha.ibc.IbcGateway" not in args:
            continue
        count += 1
        try:
            cgroup = (candidate / "cgroup").read_text()
            if re.search(r"(?:^|/)ibgateway\.service(?:/|$)", cgroup, re.M):
                in_service += 1
            else:
                outside_service += 1
        except OSError:
            unknown_service += 1
        try:
            rss = re.search(r"(?m)^VmRSS:\s*(\d+)\s+kB", (candidate / "status").read_text())
            if rss:
                rss_kib += int(rss.group(1))
                known_rss += 1
        except OSError:
            pass
    print(f"gateway_java_process_count={count}", flush=True)
    print(f"gateway_java_in_service_count={in_service}", flush=True)
    print(f"gateway_java_outside_service_count={outside_service}", flush=True)
    print(f"gateway_java_service_unknown_count={unknown_service}", flush=True)
    print(f"gateway_java_rss_mib={rss_kib // 1024 if known_rss == count and count else 'unknown'}", flush=True)


def login_evidence(log_text: str) -> str:
    # Only fixed classifications leave the VM. The explicit UI events are more
    # reliable than config keys containing 'login', 'password' or '2FA'.
    progress = "no_current_login_evidence"
    for line in log_text.splitlines():
        if re.search(r"autorestart file found|Re-starting session", line, re.I):
            progress = "cached_session_login"
        elif re.search(r"Click button: (?:Paper Log In|Log In|Live Log In)", line, re.I):
            progress = "credential_login_submitted"
        elif re.search(r"detected dialog entitled: Second Factor Authentication.*event=(?:Opened|Focused)", line, re.I):
            progress = "second_factor_dialog"
        elif re.search(r"detected dialog entitled: \*\* no title \*\*.*event=(?:Opened|Focused)", line, re.I):
            progress = "untitled_dialog_after_login"
        elif re.search(r"Login has completed", line, re.I):
            progress = "login_completed_api_not_verified"
        elif re.search(r"Unrecognized Username or Password|Invalid username or password", line, re.I):
            progress = "credentials_rejected"
    return progress


def print_recent_login_evidence(root: Path = Path("/home/poma/ibc/logs")) -> None:
    try:
        logs = [p for p in root.glob("*.txt") if p.is_file() and not p.is_symlink()]
        if not logs:
            logs = [p for p in root.glob("*.log") if p.is_file() and not p.is_symlink()]
        newest = max(logs, key=lambda p: p.stat().st_mtime)
        age = max(0, int(time.time() - newest.stat().st_mtime))
        with newest.open("rb") as file:
            file.seek(max(0, newest.stat().st_size - 128 * 1024))
            evidence = login_evidence(file.read().decode(errors="replace"))
        print(f"gateway_latest_ibc_log_age_seconds={age}", flush=True)
        print(f"gateway_latest_ibc_login_evidence={evidence}", flush=True)
    except (OSError, ValueError):
        print("gateway_latest_ibc_login_evidence=unavailable", flush=True)


def schedule_status() -> str:
    try:
        result = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5, check=False)
        if result.returncode != 0:
            return "absent_or_unreadable"
        entries = [line for line in result.stdout.splitlines() if not line.lstrip().startswith("#")]
        return "reconcile_present" if any("reconcile-orders" in line for line in entries) else "reconcile_missing"
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"


def sample_dialog() -> DialogSample:
    """Keep the screenshot in a private temporary directory on the VM only."""
    env = {**os.environ, "DISPLAY": ":99", "OMP_THREAD_LIMIT": "1"}
    try:
        with tempfile.TemporaryDirectory(prefix="poma-gateway-dialog-") as directory:
            samples = []
            captured = False
            # First inspect the focused window as a text block, then the whole display
            # as sparse text if the first pass is inconclusive. Both files stay local.
            for mode, args, psm in (("focused", ["-u"], "6"), ("screen", [], "11")):
                screenshot = Path(directory) / f"{mode}.png"
                capture = subprocess.run(
                    ["scrot", "-z", *args, str(screenshot)], env=env, capture_output=True, timeout=8, check=False,
                )
                if capture.returncode != 0 or not screenshot.is_file():
                    continue
                captured = True
                try:
                    ocr = subprocess.run(
                        ["tesseract", str(screenshot), "stdout", "-l", "eng", "--psm", psm],
                        env=env, capture_output=True, text=True, errors="replace", timeout=12, check=False,
                    )
                except subprocess.TimeoutExpired:
                    continue
                if ocr.returncode != 0:
                    continue
                sample = summarize_ocr(ocr.stdout)
                samples.append(sample)
                if sample.category not in TRANSIENT_CATEGORIES:
                    return sample
            if not samples:
                return DialogSample("ocr_failed" if captured else "screen_capture_failed")
            hints = tuple(sorted({hint for sample in samples for hint in sample.hints}))
            statuses = {sample.text_status for sample in samples}
            text_status = "readable" if "readable" in statuses else "sparse" if "sparse" in statuses else "empty"
            category = next(
                (sample.category for sample in samples if sample.category != "unclassified"), "unclassified",
            )
            return DialogSample(category, hints, text_status)
    except (OSError, subprocess.TimeoutExpired):
        return DialogSample("capture_or_ocr_unavailable")


def main() -> int:
    print("=== DEV Gateway dialog diagnostics (no raw screenshot or OCR text) ===", flush=True)
    memory = available_memory_mib()
    print(f"vm_available_memory_mib={memory}", flush=True)
    print(f"vm_disk_free_mib={shutil.disk_usage('/').free // (1024 * 1024)}", flush=True)
    print(f"poma_schedule={schedule_status()}", flush=True)
    print_gateway_resource_status()
    print_gateway_java_status()
    print_recent_login_evidence()
    builds = installed_gateway_builds()
    label = launcher_version_label()
    print(f"gateway_jar_builds={','.join(map(str, builds)) or 'unknown'}", flush=True)
    print(f"ibc_launcher_version_label={label} (may be a synthetic directory label)", flush=True)
    if len(builds) == 1 and label.isdigit() and int(label) != builds[0]:
        print("gateway_launcher_label_mismatch=yes", flush=True)
    listening = api_listening()
    print(f"ibkr_api_tcp_listening={'yes' if listening else 'no'} (not authentication proof)", flush=True)
    if listening:
        print("GATEWAY_DIALOG_CATEGORY=api_socket_open_verify_authenticated_readiness", flush=True)
        return 0
    alternative_ports = [port for port in (4001, 4002) if api_listening(port)]
    print(f"gateway_alternative_tcp_ports={','.join(map(str, alternative_ports)) or 'none'}", flush=True)
    if alternative_ports:
        print("GATEWAY_DIALOG_CATEGORY=alternate_api_socket_open_verify_port_configuration", flush=True)
        return 0
    if not shutil.which("scrot") or not shutil.which("tesseract"):
        print("GATEWAY_DIALOG_CATEGORY=ocr_tools_missing", flush=True)
        print("Rerun DEV Reconcile Diagnostics with install_ocr_tools enabled to opt in to the packages.")
        return 0
    if memory is None or memory < 128:
        print("GATEWAY_DIALOG_CATEGORY=insufficient_available_memory_for_ocr", flush=True)
        return 0
    for attempt in range(1, 4):
        if api_listening():
            print("GATEWAY_DIALOG_CATEGORY=api_socket_open_verify_authenticated_readiness", flush=True)
            return 0
        current_memory = available_memory_mib()
        if current_memory is None or current_memory < 128:
            print("GATEWAY_DIALOG_CATEGORY=insufficient_available_memory_for_ocr", flush=True)
            return 0
        sample = sample_dialog()
        category = sample.category
        print(f"gateway_dialog_sample_{attempt}={category}", flush=True)
        print(f"gateway_dialog_sample_{attempt}_ocr_text={sample.text_status}", flush=True)
        print(f"gateway_dialog_sample_{attempt}_hints={','.join(sample.hints) or 'none'}", flush=True)
        if category not in TRANSIENT_CATEGORIES or attempt == 3:
            print(f"GATEWAY_DIALOG_CATEGORY={category}", flush=True)
            return 0
        time.sleep(12)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
