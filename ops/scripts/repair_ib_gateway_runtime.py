#!/usr/bin/env python3
# ruff: noqa: E501
from __future__ import annotations

import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

APP_USER = "poma"
IB_GATEWAY_DIR = Path("/opt/ibgateway")
IB_GATEWAY_INSTALLER_URL = "https://download2.interactivebrokers.com/installers/ibgateway/latest-standalone/ibgateway-latest-standalone-linux-x64.sh"
IBC_VERSION = "3.24.2"
DEV_RECOVERY_IBC_VERSION = "3.24.2"
IBC_DIR = Path("/opt/ibc")
IBC_ZIP_URL = f"https://github.com/IbcAlpha/IBC/releases/download/{IBC_VERSION}/IBCLinux-{IBC_VERSION}.zip"
IB_GATEWAY_RUNTIME_DIR = Path("/run/poma-ibgateway")
IB_GATEWAY_LOG_DIR = Path("/var/log/poma/ibgateway")
LEGACY_RUNTIME_DIR = Path("/tmp/poma-ibgateway")

APT_PACKAGES = (
    "ca-certificates",
    "curl",
    "fluxbox",
    "netcat-openbsd",
    "openjdk-17-jre-headless",
    "procps",
    "unzip",
    "x11vnc",
    "xterm",
    "xvfb",
)
REQUIRED_COMMAND_PACKAGES = {
    "Xvfb": "xvfb",
    "curl": "curl",
    "fluxbox": "fluxbox",
    "java": "openjdk-17-jre-headless",
    "nc": "netcat-openbsd",
    "unzip": "unzip",
    "x11vnc": "x11vnc",
}


# Bounded timeouts (seconds) so a stalled network fetch, dpkg lock, or interactive
# installer can never hang the IB Gateway Ops job indefinitely. The CI job also sets
# timeout-minutes as a final backstop.
APT_TIMEOUT_SECONDS = 600
DOWNLOAD_TIMEOUT_SECONDS = 600
INSTALLER_TIMEOUT_SECONDS = 600
NETWORK_RETRIES = 5
DEV_DOWNLOAD_TIMEOUT_SECONDS = 120
DEV_INSTALLER_TIMEOUT_SECONDS = 900
MIN_GATEWAY_BUILD = 1051


def _timeout_prefix(seconds: int) -> list[str]:
    timeout_bin = shutil.which("timeout")
    if timeout_bin is None:
        return []
    return [timeout_bin, "--kill-after=30s", str(seconds)]


def run(
    command: list[str],
    *,
    check: bool = True,
    timeout_seconds: int | None = None,
) -> subprocess.CompletedProcess[str]:
    if timeout_seconds is not None:
        command = _timeout_prefix(timeout_seconds) + command
    # Always detach stdin: a never-prompted installer or apt-get can otherwise block
    # forever waiting on a TTY when this runs non-interactively over SSH.
    return subprocess.run(command, check=check, text=True, stdin=subprocess.DEVNULL)


def run_with_retry(
    command: list[str],
    *,
    timeout_seconds: int,
    attempts: int = NETWORK_RETRIES,
    context: str,
) -> None:
    for attempt in range(1, attempts + 1):
        result = run(command, check=False, timeout_seconds=timeout_seconds)
        if result.returncode == 0:
            return
        print(
            f"{context} failed (exit {result.returncode}); "
            f"attempt {attempt}/{attempts}."
        )
    raise RuntimeError(f"{context} failed after {attempts} attempts")


def stop_gateway_service() -> None:
    run(["systemctl", "stop", "ibgateway"], check=False)


def ensure_app_user() -> None:
    if run(["id", APP_USER], check=False).returncode == 0:
        return
    run(["useradd", "--create-home", "--shell", "/bin/bash", APP_USER])


def chown_recursive(path: Path) -> None:
    if path.exists():
        run(["chown", "-R", f"{APP_USER}:{APP_USER}", str(path)])


def ensure_runtime_packages() -> None:
    missing_packages = sorted(
        {
            package
            for command, package in REQUIRED_COMMAND_PACKAGES.items()
            if shutil.which(command) is None
        }
    )
    if not missing_packages:
        return

    print(
        "Installing missing IB Gateway runtime packages: "
        + ", ".join(missing_packages)
    )
    # On a freshly booted VM cloud-init/unattended-upgrades may still hold the dpkg lock.
    # Bound the wait (DPkg::Lock::Timeout) and the whole call, and retry transient failures
    # instead of blocking the deploy indefinitely.
    apt_env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    lock_opt = ["-o", "DPkg::Lock::Timeout=300"]
    for command, context in (
        (["apt-get", *lock_opt, "update"], "apt-get update"),
        (["apt-get", *lock_opt, "install", "-y", *APT_PACKAGES], "apt-get install"),
    ):
        for attempt in range(1, NETWORK_RETRIES + 1):
            result = subprocess.run(
                _timeout_prefix(APT_TIMEOUT_SECONDS) + command,
                check=False,
                text=True,
                stdin=subprocess.DEVNULL,
                env=apt_env,
            )
            if result.returncode == 0:
                break
            print(
                f"{context} failed (exit {result.returncode}); "
                f"attempt {attempt}/{NETWORK_RETRIES}."
            )
        else:
            raise RuntimeError(f"{context} failed after {NETWORK_RETRIES} attempts")


def ensure_runtime_dirs() -> None:
    for path, mode in (
        (Path("/home/poma/Jts"), 0o700),
        (Path("/home/poma/ibc/logs"), 0o700),
        (IB_GATEWAY_RUNTIME_DIR, 0o700),
        (IB_GATEWAY_LOG_DIR, 0o750),
        (LEGACY_RUNTIME_DIR, 0o700),
    ):
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(mode)
        chown_recursive(path)

    chown_recursive(Path("/home/poma/ibc"))


def find_gateway_executable() -> Path | None:
    candidates = [
        path
        for path in IB_GATEWAY_DIR.glob("**/ibgateway")
        if path.is_file() and os.access(path, os.X_OK)
    ]
    return sorted(candidates)[-1] if candidates else None


def find_gateway_jars_dirs() -> list[Path]:
    return sorted(
        path
        for path in IB_GATEWAY_DIR.glob("**/jars")
        if path.is_dir() and any(path.glob("*.jar"))
    )


def has_gateway_artifacts() -> bool:
    return find_gateway_executable() is not None or bool(find_gateway_jars_dirs())


def installed_gateway_builds() -> set[int]:
    return {
        int(match.group(1))
        for directory in find_gateway_jars_dirs()
        for jar in directory.glob("*.jar")
        if (match := re.fullmatch(r"(?:jts4launch|twslaunch)-(\d{4,5})\.jar", jar.name))
    }


def gateway_build_supported() -> bool:
    builds = installed_gateway_builds()
    return len(builds) == 1 and min(builds) >= MIN_GATEWAY_BUILD


def require_supported_gateway() -> None:
    builds = installed_gateway_builds()
    print(f"GATEWAY_INSTALLED_BUILDS={','.join(map(str, sorted(builds))) or 'unknown'}", flush=True)
    if not gateway_build_supported():
        raise RuntimeError(
            f"GATEWAY_API_COMPATIBILITY=unsupported; required build >= {MIN_GATEWAY_BUILD}. "
            "Do not attempt authentication or arm cron with an obsolete Gateway."
        )
    print("GATEWAY_API_COMPATIBILITY=supported", flush=True)


def ensure_ib_gateway_installed(*, recovery: bool = False) -> None:
    if has_gateway_artifacts():
        chown_recursive(IB_GATEWAY_DIR)
        return
    if IB_GATEWAY_DIR.exists():
        shutil.rmtree(IB_GATEWAY_DIR)

    download_timeout = DEV_DOWNLOAD_TIMEOUT_SECONDS if recovery else DOWNLOAD_TIMEOUT_SECONDS
    install_timeout = DEV_INSTALLER_TIMEOUT_SECONDS if recovery else INSTALLER_TIMEOUT_SECONDS
    attempts = 1 if recovery else NETWORK_RETRIES
    print(f"Installing IB Gateway into {IB_GATEWAY_DIR}")
    IB_GATEWAY_DIR.mkdir(parents=True, exist_ok=True)
    fd, installer_name = tempfile.mkstemp(
        prefix="ibgateway-installer.", suffix=".sh", dir="/tmp"
    )
    os.close(fd)
    installer = Path(installer_name)
    try:
        run_with_retry(
            [
                "curl",
                "-fsSL",
                "--connect-timeout",
                "30",
                "--max-time",
                str(download_timeout),
                "--retry",
                "0" if recovery else "3",
                "--retry-delay",
                "5",
                "--retry-all-errors",
                IB_GATEWAY_INSTALLER_URL,
                "-o",
                str(installer),
            ],
            timeout_seconds=download_timeout + 15,
            attempts=attempts,
            context="IB Gateway installer download",
        )
        installer.chmod(0o700)
        # -q is install4j unattended mode; bound it and keep stdin detached so a prompt
        # (e.g. when the installer cannot run unattended) can never hang the job.
        run(
            ["bash", str(installer), "-q", "-dir", str(IB_GATEWAY_DIR)],
            timeout_seconds=install_timeout,
        )
    finally:
        installer.unlink(missing_ok=True)

    if not has_gateway_artifacts():
        raise RuntimeError(
            "IB Gateway installer completed but no executable or jars were found under "
            f"{IB_GATEWAY_DIR}"
        )
    require_supported_gateway()
    chown_recursive(IB_GATEWAY_DIR)


def ensure_ibc_installed(version: str = IBC_VERSION, *, recovery: bool = False) -> None:
    gatewaystart = IBC_DIR / "gatewaystart.sh"
    if gatewaystart.exists():
        chown_recursive(IBC_DIR)
        return

    download_timeout = DEV_DOWNLOAD_TIMEOUT_SECONDS if recovery else DOWNLOAD_TIMEOUT_SECONDS
    attempts = 1 if recovery else NETWORK_RETRIES
    print(f"Installing IBC {version} into {IBC_DIR}")
    shutil.rmtree(IBC_DIR, ignore_errors=True)
    IBC_DIR.mkdir(parents=True, exist_ok=True)
    fd, zip_name = tempfile.mkstemp(prefix="ibc.", suffix=".zip", dir="/tmp")
    os.close(fd)
    ibc_zip = Path(zip_name)
    try:
        run_with_retry(
            [
                "curl",
                "-fsSL",
                "--connect-timeout",
                "30",
                "--max-time",
                str(download_timeout),
                "--retry",
                "0" if recovery else "3",
                "--retry-delay",
                "5",
                "--retry-all-errors",
                f"https://github.com/IbcAlpha/IBC/releases/download/{version}/IBCLinux-{version}.zip",
                "-o",
                str(ibc_zip),
            ],
            timeout_seconds=download_timeout + 15,
            attempts=attempts,
            context="IBC download",
        )
        run(["unzip", "-q", str(ibc_zip), "-d", str(IBC_DIR)], timeout_seconds=120)
    finally:
        ibc_zip.unlink(missing_ok=True)

    for script in list(IBC_DIR.glob("*.sh")) + list((IBC_DIR / "scripts").glob("*.sh")):
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    if not gatewaystart.exists():
        raise RuntimeError(f"IBC installer completed but {gatewaystart} is still missing")
    chown_recursive(IBC_DIR)


def verify_dev_recovery() -> bool:
    if os.environ.get("POMA_DEV_GATEWAY_REFRESH") != "1":
        return False
    if socket.gethostname().split(".")[0] != "poma-dev-free-tier":
        raise RuntimeError("DEV recovery refresh refused on non-DEV host")
    env = Path("/opt/poma/.env").read_text()
    if [line for line in env.splitlines() if line.startswith("TRADING_MODE=")] != ["TRADING_MODE=paper"]:
        raise RuntimeError("DEV recovery refresh refused without verified paper configuration")
    return True


def preserve_and_refresh(path: Path, install, *, label: str, valid=None, retry_interrupted=False) -> bool:
    """One reversible refresh only; never overwrite the pre-recovery installation."""
    backup = path.with_name(path.name + ".poma-pre-recovery")
    if path.is_symlink() or backup.is_symlink():
        raise RuntimeError("runtime install or backup path is a symlink")
    if backup.exists():
        if not backup.is_dir():
            raise RuntimeError("runtime backup is not a directory")
        # Recover even if an earlier Actions run was interrupted mid-install.
        if not path.is_dir() or (valid is not None and not valid()):
            if path.exists():
                shutil.rmtree(path)
            backup.rename(path)
            print(f"DEV_RUNTIME_REFRESH_{label}=interrupted_previous_install_restored", flush=True)
            if not retry_interrupted:
                return False
        else:
            print(f"DEV_RUNTIME_REFRESH_{label}=already_attempted", flush=True)
            return False
    if not path.exists():
        install()
        return True
    if not path.is_dir():
        raise RuntimeError("runtime install path is not a directory")
    path.rename(backup)
    try:
        install()
        if valid is not None and not valid():
            raise RuntimeError("refreshed installation failed validation")
    except Exception as exc:
        print(f"DEV_RUNTIME_REFRESH_{label}_ERROR={type(exc).__name__}: {exc}", flush=True)
        # Failed download/installer never leaves a missing or partial runtime.
        if path.exists():
            shutil.rmtree(path)
        backup.rename(path)
        print(f"DEV_RUNTIME_REFRESH_{label}=failed_previous_install_restored", flush=True)
        return False
    print(f"DEV_RUNTIME_REFRESH_{label}=previous_install_preserved", flush=True)
    return True


def refresh_dev_runtime() -> None:
    if shutil.disk_usage("/opt").free < 2048 * 1024 * 1024:
        print("DEV_RUNTIME_REFRESH=skipped_insufficient_disk", flush=True)
        return
    preserve_and_refresh(
        IBC_DIR, lambda: ensure_ibc_installed(DEV_RECOVERY_IBC_VERSION, recovery=True), label="IBC",
        valid=lambda: (IBC_DIR / "gatewaystart.sh").is_file() and (IBC_DIR / "IBC.jar").is_file(),
    )
    if not gateway_build_supported():
        preserve_and_refresh(
            IB_GATEWAY_DIR, lambda: ensure_ib_gateway_installed(recovery=True),
            label="GATEWAY", valid=gateway_build_supported, retry_interrupted=True,
        )
    require_supported_gateway()
    if os.environ.get("POMA_DEV_PRIVATE_DIALOG") == "1":
        required = ("scrot", "tesseract", "xprop", "xwininfo", "xdotool")
        if not all(shutil.which(tool) for tool in required):
            result = run(
                ["apt-get", "-o", "DPkg::Lock::Timeout=20", "install", "-y", "--no-install-recommends",
                 "scrot", "tesseract-ocr", "tesseract-ocr-eng", "x11-utils", "xdotool"],
                check=False, timeout_seconds=90,
            )
            print(f"DEV_RUNTIME_OCR_INSTALL_STATUS={result.returncode}", flush=True)


def main() -> int:
    if sys.argv[1:] == ["--check-build"]:
        require_supported_gateway()
        return 0
    refresh = verify_dev_recovery()
    stop_gateway_service()
    ensure_runtime_packages()
    ensure_app_user()
    ensure_runtime_dirs()
    if refresh:
        refresh_dev_runtime()
    ensure_ib_gateway_installed()
    require_supported_gateway()
    ensure_ibc_installed()
    print("IB Gateway runtime artifacts, packages, and directories are repaired.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
