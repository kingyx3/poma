#!/usr/bin/env python3
"""Force a credential-based DEV paper login; never touch broker/ledger/settings data.

The IBC launcher searches Jts for an encrypted file named autorestart. Preserving
a stale file across systemctl restart can cause repeated token-based logins.
Run as poma only while ibgateway is stopped. No token names or bytes are logged.
"""
from __future__ import annotations

import argparse
import os
import socket
import stat
import subprocess
from pathlib import Path

APP_ENV = Path("/opt/poma/.env")
IBC_CONFIG = Path("/home/poma/ibc/config.ini")
SETTINGS = Path("/home/poma/Jts")


class RecoveryRefused(Exception):
    pass


def mode_at(path: Path, key: str) -> str | None:
    values = [
        line.split("=", 1)[1].strip().strip("\"'")
        for line in path.read_text().splitlines()
        if line.startswith(key + "=")
    ]
    return values[0] if len(values) == 1 else None


def verify_dev_paper() -> None:
    if socket.gethostname().split(".")[0] != "poma-dev-free-tier":
        raise RecoveryRefused("not_dev_host")
    if mode_at(APP_ENV, "TRADING_MODE") != "paper" or mode_at(IBC_CONFIG, "TradingMode") != "paper":
        raise RecoveryRefused("not_paper_configuration")


def verify_stopped() -> None:
    result = subprocess.run(
        ["systemctl", "show", "ibgateway", "--property=ActiveState", "--value"],
        capture_output=True, text=True, timeout=10, check=False,
    )
    if result.returncode != 0 or result.stdout.strip() != "inactive":
        raise RecoveryRefused("gateway_not_stopped")
    # Refuse if a separately launched Java/IBC process is still alive.
    result = subprocess.run(
        ["pgrep", "-u", str(os.getuid()), "-f", r"ibcalpha\.ibc\.IbcGateway"],
        capture_output=True, timeout=10, check=False,
    )
    if result.returncode != 1:
        raise RecoveryRefused("gateway_process_present_or_unknown")


def clear_autorestart_tokens(root: Path) -> int:
    """IBC recognizes a token in an immediate child settings directory.

    Validate every candidate before removing any. Don't follow directory or file
    symlinks, inspect token values, or remove any other local or broker state.
    """
    if root.is_symlink() or not root.is_dir() or root.resolve() != root:
        raise RecoveryRefused("settings_directory_not_verified")
    candidates = []
    for child in root.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        token = child / "autorestart"
        try:
            info = token.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise RecoveryRefused("autorestart_token_not_verified")
        candidates.append(token)
    for token in candidates:
        token.unlink()
    return len(candidates)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Validate DEV paper mode before stopping Gateway.")
    args = parser.parse_args()
    try:
        verify_dev_paper()
        if args.check:
            print("GATEWAY_COLD_LOGIN=dev_paper_verified")
            return 0
        verify_stopped()
        count = clear_autorestart_tokens(SETTINGS)
        print(f"GATEWAY_COLD_LOGIN=credential_login_required; cached_autorestart_tokens_removed={count}", flush=True)
        return 0
    except RecoveryRefused as exc:
        print(f"GATEWAY_COLD_LOGIN=refused_{exc}", flush=True)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        print("GATEWAY_COLD_LOGIN=failed_safely", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
