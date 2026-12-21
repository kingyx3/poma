#!/usr/bin/env python3
"""Force a credential-based DEV paper login; never touch broker or ledger data.

The IBC launcher searches Jts for an encrypted file named autorestart. Preserving
a stale file across systemctl restart can cause repeated token-based logins.
Run as poma only while ibgateway is stopped. No token names or bytes are logged.
An unhealthy DEV paper profile can be preserved and replaced exactly once.
"""
from __future__ import annotations

import argparse
import os
import socket
import stat
import subprocess
import tempfile
from pathlib import Path

APP_ENV = Path("/opt/poma/.env")
IBC_CONFIG = Path("/home/poma/ibc/config.ini")
SETTINGS = Path("/home/poma/Jts")
PRIVATE_LOGS = Path("/home/poma/ibc/private-dialog-logs")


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


def reset_profile_once(root: Path) -> str:
    """Preserve the complete old Gateway profile; start with new local settings only."""
    if (root.is_symlink() or not root.is_dir() or root.resolve() != root
            or root.stat().st_uid != os.getuid()):
        raise RecoveryRefused("settings_directory_not_verified")
    backup = root.with_name(root.name + ".poma-pre-recovery")
    if backup.is_symlink():
        raise RecoveryRefused("profile_backup_not_verified")
    if backup.exists():
        if not backup.is_dir() or backup.stat().st_uid != os.getuid():
            raise RecoveryRefused("profile_backup_not_verified")
        return "backup_already_exists"
    if not any(root.iterdir()):
        return "already_empty"
    root.chmod(0o700)
    root.rename(backup)
    try:
        root.mkdir(mode=0o700)
    except OSError:
        backup.rename(root)
        raise
    return "original_profile_preserved"


def prepare_private_trace(config: Path, directory: Path) -> None:
    """Trace exactly one launch using a separate private config and output path."""
    if (config.is_symlink() or not config.is_file() or config.stat().st_uid != os.getuid()
            or config.stat().st_nlink != 1):
        raise RecoveryRefused("config_not_verified")
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid():
        raise RecoveryRefused("private_log_directory_not_verified")
    directory.chmod(0o700)
    settings = {"LogStructureScope": "untitled", "LogStructureWhen": "open"}
    # The old LogComponents option may override the modern settings.
    lines = [line for line in config.read_text().splitlines()
             if line.split("=", 1)[0].strip() not in {*settings, "LogComponents"}]
    lines.extend(f"{key}={value}" for key, value in settings.items())
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as file:
        pending = Path(file.name)
        try:
            file.write("\n".join(lines) + "\n")
            file.flush()
            os.fchmod(file.fileno(), 0o600)
            pending.replace(directory / "trace.ini")
        finally:
            pending.unlink(missing_ok=True)
    # An atomic marker is consumed by the engine before launching Java. The
    # normal IBC configuration is unchanged even on a canceled Actions run.
    marker = directory / "trace-next-launch"
    marker.unlink(missing_ok=True)
    marker.touch(mode=0o600, exist_ok=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Validate DEV paper mode before stopping Gateway.")
    parser.add_argument("--fresh-profile", action="store_true", help="Preserve and replace the DEV paper profile once.")
    args = parser.parse_args()
    try:
        verify_dev_paper()
        if args.check:
            print("GATEWAY_COLD_LOGIN=dev_paper_verified")
            return 0
        verify_stopped()
        if args.fresh_profile:
            print(f"GATEWAY_PAPER_PROFILE={reset_profile_once(SETTINGS)}", flush=True)
            prepare_private_trace(IBC_CONFIG, PRIVATE_LOGS)
            print("GATEWAY_PRIVATE_TRACE=enabled_vm_only", flush=True)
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

