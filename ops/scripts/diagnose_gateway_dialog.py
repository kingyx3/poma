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
    ("network_or_broker_connection", r"(?:unable|failed|cannot|could not) to (?:connect|reach)|"
     r"connection (?:failed|refused|timed out|lost)|network (?:error|unavailable)|"
     r"(?:server|connection) (?:is )?unreachable|check your (?:internet|network)"),
    ("login_rejected_unspecified", r"(?:login|log in|authentication|logon) (?:has )?"
     r"(?:failed|denied|rejected|timed out)|unable to (?:log in|login|authenticate)"),
    ("login_in_progress", r"authenticating|connecting to (?:server|ibkr)|logging in"),
    ("login_screen", r"paper log\s*in|live log\s*in|(?:user\s*name|password).{0,80}log\s*in"),
)
TRANSIENT_CATEGORIES = {"login_in_progress", "login_screen", "unclassified"}


def classify_dialog(ocr_text: str) -> str:
    normalized = " ".join(ocr_text.casefold().split())
    for category, pattern in DIALOG_PATTERNS:
        if re.search(pattern, normalized):
            return category
    return "unclassified"


def api_listening() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 7497), timeout=2):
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


def schedule_status() -> str:
    try:
        result = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5, check=False)
        if result.returncode != 0:
            return "absent_or_unreadable"
        entries = [line for line in result.stdout.splitlines() if not line.lstrip().startswith("#")]
        return "reconcile_present" if any("reconcile-orders" in line for line in entries) else "reconcile_missing"
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"


def sample_dialog() -> str:
    """Keep the screenshot in a private temporary directory on the VM only."""
    env = {**os.environ, "DISPLAY": ":99", "OMP_THREAD_LIMIT": "1"}
    try:
        with tempfile.TemporaryDirectory(prefix="poma-gateway-dialog-") as directory:
            screenshot = Path(directory) / "screen.png"
            capture = subprocess.run(
                ["scrot", "-z", str(screenshot)], env=env, capture_output=True, timeout=10, check=False,
            )
            if capture.returncode != 0 or not screenshot.is_file():
                return "screen_capture_failed"
            ocr = subprocess.run(
                ["tesseract", str(screenshot), "stdout", "-l", "eng", "--psm", "11"],
                env=env, capture_output=True, text=True, errors="replace", timeout=25, check=False,
            )
            if ocr.returncode != 0:
                return "ocr_failed"
            return classify_dialog(ocr.stdout)
    except (OSError, subprocess.TimeoutExpired):
        return "capture_or_ocr_unavailable"


def main() -> int:
    print("=== DEV Gateway dialog diagnostics (no raw screenshot or OCR text) ===", flush=True)
    memory = available_memory_mib()
    print(f"vm_available_memory_mib={memory}", flush=True)
    print(f"vm_disk_free_mib={shutil.disk_usage('/').free // (1024 * 1024)}", flush=True)
    print(f"poma_schedule={schedule_status()}", flush=True)
    listening = api_listening()
    print(f"ibkr_api_tcp_listening={'yes' if listening else 'no'} (not authentication proof)", flush=True)
    if listening:
        print("GATEWAY_DIALOG_CATEGORY=api_socket_open_verify_authenticated_readiness", flush=True)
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
        category = sample_dialog()
        print(f"gateway_dialog_sample_{attempt}={category}", flush=True)
        if category not in TRANSIENT_CATEGORIES or attempt == 3:
            print(f"GATEWAY_DIALOG_CATEGORY={category}", flush=True)
            return 0
        time.sleep(12)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
