#!/usr/bin/env python3
"""Pause or arm POMA cron across names sharing the application UID."""
from __future__ import annotations

import argparse
import os
import pwd
import re
import subprocess
from pathlib import Path

APP_DIR = Path("/opt/poma")
JOB_RE = re.compile(r"\bpoma\s+(?:monitor|reconcile-orders)\b")


def is_poma_job(line: str) -> bool:
    return not line.lstrip().startswith("#") and "/opt/poma" in line and bool(JOB_RE.search(line))


def aliases() -> tuple[str, list[str]]:
    uid = pwd.getpwnam("poma").pw_uid
    if uid == 0:
        raise RuntimeError("POMA user resolves to root")
    canonical = pwd.getpwuid(uid).pw_name
    return canonical, sorted({entry.pw_name for entry in pwd.getpwall() if entry.pw_uid == uid} | {canonical, "poma"})


def read_cron(user: str) -> list[str]:
    result = subprocess.run(
        ["crontab", "-u", user, "-l"], capture_output=True, text=True,
        env={**os.environ, "LC_ALL": "C"}, timeout=20, check=False,
    )
    if result.returncode == 1 and "no crontab for" in result.stderr.lower():
        return []
    result.check_returncode()
    return result.stdout.splitlines()


def write_cron(user: str, lines: list[str]) -> None:
    subprocess.run(
        ["crontab", "-u", user, "-"], input="\n".join(lines) + "\n",
        text=True, timeout=20, check=True,
    )


def pause() -> None:
    _, users = aliases()
    for user in users:
        lines = read_cron(user)
        kept = [line for line in lines if not is_poma_job(line)]
        if kept != lines:
            write_cron(user, kept)
    for user in users:
        if any(is_poma_job(line) for line in read_cron(user)):
            raise RuntimeError(f"Schedule pause verification failed for {user}")
    print("POMA_SCHEDULE=paused_verified_all_uid_aliases", flush=True)


def enable(mode: str) -> None:
    pause()
    config = (APP_DIR / ".env").read_text().splitlines()
    if [line for line in config if line.startswith("TRADING_MODE=")] != [f"TRADING_MODE={mode}"]:
        raise RuntimeError("Schedule mode does not match deployed app")
    if mode == "live" and [line for line in config if line.startswith("ALLOW_LIVE_TRADING=")] != [
        "ALLOW_LIVE_TRADING=true"
    ]:
        raise RuntimeError("Live schedule requires explicit live trading authorization")
    jobs = [line for line in (APP_DIR / "ops/cron/poma.cron").read_text().splitlines() if is_poma_job(line)]
    if len(jobs) != 2 or sum(" poma monitor" in job for job in jobs) != 1 or sum(
        " poma reconcile-orders" in job for job in jobs
    ) != 1:
        raise RuntimeError("Expected exactly one monitor and one reconcile job")
    canonical, users = aliases()
    write_cron(canonical, read_cron(canonical) + jobs)
    # Debian's crontab may resolve both names to the same spool. Verify actual
    # contents of each alias; a noncanonical entry may be an identical view.
    for user in users:
        installed = [line for line in read_cron(user) if is_poma_job(line)]
        if (user == canonical and installed != jobs) or (user != canonical and installed not in ([], jobs)):
            pause()
            raise RuntimeError(f"Schedule activation verification failed for {user}")
    subprocess.run(["systemctl", "restart", "cron"], check=True, timeout=30)
    print("POMA_SCHEDULE=enabled_verified", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["pause", "paper", "live"])
    action = parser.parse_args().action
    if action == "pause":
        pause()
    else:
        enable(action)


if __name__ == "__main__":
    main()
