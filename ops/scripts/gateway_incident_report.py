#!/usr/bin/env python3
"""One bounded DEV paper incident report: no raw logs, secrets, or screenshots in GHA."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import shutil
import socket
import subprocess
from pathlib import Path
from urllib.parse import urlencode

if __package__:
    from . import cold_paper_gateway_login as cold
    from . import diagnose_gateway_dialog as dialog
    from . import diagnose_ib_gateway_runtime as runtime
    from . import send_private_gateway_dialog as private
else:
    import cold_paper_gateway_login as cold
    import diagnose_gateway_dialog as dialog
    import diagnose_ib_gateway_runtime as runtime
    import send_private_gateway_dialog as private

# IBKR's published Desktop TWS connectivity hosts; TCP 4001 is login/orders,
# 4000 is market data. Test both US and Asian/European regions, without login.
HOSTS = ("ndc1.ibllc.com", "cdc1.ibllc.com", "zdc1.ibllc.com", "hdc1.ibllc.com", "sdc1.ibllc.com")
FINDINGS = (
    ("browser_license_or_render_failure", r"failed to create browser|jxbrowser.{0,80}(?:license|exception|failed)"),
    ("network_dns_error", r"UnknownHostException|Name or service not known|Temporary failure in name resolution"),
    ("network_timeout", r"SocketTimeoutException|ConnectException|connection timed out|connection to server failed"),
    ("tls_failure", r"SSLHandshakeException|PKIX path building failed|certificate expired|SSLPeerUnverifiedException"),
    ("jvm_out_of_memory", r"OutOfMemoryError|Cannot allocate memory|unable to create native thread"),
    ("jvm_incompatible_version", r"UnsupportedClassVersionError|Unsupported major.minor version"),
    ("jvm_module_or_dependency_error", r"NoClassDefFoundError|InaccessibleObjectException|UnsatisfiedLinkError"),
    ("display_error", r"AWTError|Can't connect to X11|HeadlessException"),
    ("java_deadlock", r"Found one Java-level deadlock"),
    ("settings_io_error", r"FileNotFoundException|AccessDeniedException|Permission denied|No space left on device"),
    ("explicit_credentials_rejected", r"Unrecognized Username or Password|invalid username or password"),
    ("explicit_2fa_window", r"detected dialog entitled: Second Factor Authentication"),
    ("passkey_window", r"detected dialog entitled: [^;\n]*(?:passkey|WebAuthn)"),
    ("credential_login_submitted", r"Click button: (?:Paper Log In|Log In|Live Log In)"),
    ("untitled_dialog_opened", r"detected dialog entitled: \*\* no title \*\*.*event=Opened"),
    ("login_completed", r"Login has completed"),
)


def safe_findings(text: str) -> list[str]:
    return [label for label, pattern in FINDINGS if re.search(pattern, text, re.I)]


def bounded_command(args: list[str], timeout: int = 12) -> tuple[int, str]:
    try:
        result = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout, check=False)
        return result.returncode, result.stdout
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def probe(host: str, port: int) -> tuple[str, str]:
    # nc receives only fixed public vendor hosts and sends no app data.
    code, _ = bounded_command(["nc", "-z", "-w", "4", host, str(port)], timeout=8)
    value = "reachable" if code == 0 else "timeout_or_tool_unavailable" if code == -1 else "unreachable"
    return f"{host}:{port}", value


def connectivity() -> dict[str, str]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(probe, host, port) for host in HOSTS for port in (4000, 4001)]
        results = dict(future.result() for future in futures)
    for host in HOSTS:
        code, _ = bounded_command(["getent", "ahostsv4", host], timeout=6)
        results[f"dns:{host}"] = "resolved" if code == 0 else "not_resolved"
    for host in ("www.interactivebrokers.com", "download2.interactivebrokers.com"):
        code, code_text = bounded_command([
            "curl", "-sS", "--connect-timeout", "4", "--max-time", "7",
            "-o", "/dev/null", "-w", "%{http_code}", f"https://{host}/",
        ], timeout=10)
        valid = bool(re.fullmatch(r"[1-5][0-9]{2}", code_text))
        results[f"https:{host}"] = f"http_{code_text}" if code == 0 and valid else "tls_or_network_failed"
    return results


def installed_ibc_version(root: Path = Path("/opt/ibc")) -> str:
    try:
        match = re.fullmatch(r"\s*(?:IBC\s+)?(\d+\.\d+\.\d+)\s*", (root / "version").read_text())
        return match.group(1) if match else "unrecognized"
    except (OSError, UnicodeError):
        return "unavailable"


def vendor_log_findings(root: Path = Path("/home/poma/Jts")) -> list[str]:
    # Gateway vendor logs may provide errors absent from IBC's Swing trace.
    # Some files are encrypted; decoding them produces no known markers.
    try:
        marker = runtime.PRIVATE_LOGS / "launch-started"
        started = marker.stat().st_mtime_ns
        candidates = [
            path for path in (*root.glob("*.log"), *root.glob("*/*.log"), *root.glob("*.err"))
            if not path.is_symlink() and not path.parent.is_symlink() and path.is_file()
            and path.stat().st_mtime_ns >= started
        ]
        text = []
        for path in sorted(candidates, key=lambda p: p.stat().st_mtime_ns)[-6:]:
            with path.open("rb") as handle:
                handle.seek(max(0, path.stat().st_size - 131072))
                text.append(handle.read(131072).decode(errors="replace"))
        return safe_findings("\n".join(text))
    except OSError:
        return []


def capture_logs() -> str:
    # The current-launch trace is private. Read a bounded tail, then emit ONLY
    # fixed labels. Never print text, arbitrary exception messages, or paths.
    trace = runtime.private_trace_text()
    if trace:
        return trace
    if runtime.PRIVATE_LOGS.exists():
        return ""
    chunks = []
    for directory in runtime.LOG_PATHS:
        try:
            files = [p for p in directory.glob("*.txt") if p.is_file() and not p.is_symlink()]
            if not files:
                continue
            newest = max(files, key=lambda p: p.stat().st_mtime_ns)
            with newest.open("rb") as handle:
                handle.seek(max(0, newest.stat().st_size - 262144))
                chunks.append(handle.read(262144).decode(errors="replace"))
        except OSError:
            continue
    return "\n".join(chunks)


def socket_state_counts() -> dict[str, int]:
    code, data = bounded_command(["ss", "-ntp"], timeout=8)
    if code != 0:
        return {"unavailable": 1}
    counts: dict[str, int] = {}
    for line in data.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 5 or not re.search(r'users:\(\("java"', line):
            continue
        port = parts[4].rsplit(":", 1)[-1]
        if port not in ("4000", "4001", "443"):
            continue
        state = parts[0]
        if state not in {"ESTAB", "SYN-SENT", "SYN-RECV", "CLOSE-WAIT", "FIN-WAIT-1", "FIN-WAIT-2", "TIME-WAIT"}:
            state = "OTHER"
        key = f"{port}:{state}"
        counts[key] = counts.get(key, 0) + 1
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--photo", action="store_true")
    parser.add_argument("--stage", choices=("runtime", "configuration", "api-readiness", "scheduler", "unknown"),
                        default="unknown")
    args = parser.parse_args()
    if (
        socket.gethostname().split(".")[0] != "poma-dev-free-tier"
        or cold.mode_at(cold.APP_ENV, "TRADING_MODE") != "paper"
    ):
        print("GATEWAY_INCIDENT_REPORT=refused_non_dev_paper", flush=True)
        return 1

    print("===== DEV Gateway incident evidence (fixed labels only) =====", flush=True)
    print(f"INCIDENT_STAGE={args.stage}", flush=True)
    print(f"INCIDENT_PHASE={'preflight_previous_launch' if args.preflight else 'failure_snapshot'}", flush=True)
    print(f"INCIDENT_IBC_VERSION={installed_ibc_version()}", flush=True)
    print(f"INCIDENT_GATEWAY_BUILDS={','.join(map(str, dialog.installed_gateway_builds())) or 'unknown'}", flush=True)
    print(f"INCIDENT_GATEWAY_LAUNCHER_LABEL={dialog.launcher_version_label()}", flush=True)
    memory = dialog.available_memory_mib()
    print(f"INCIDENT_VM_AVAILABLE_MEMORY_MIB={memory}", flush=True)
    print(f"INCIDENT_DISK_FREE_MIB={shutil.disk_usage('/').free // (1024 * 1024)}", flush=True)
    _, clock = bounded_command(["timedatectl", "show", "--property=NTPSynchronized", "--value"])
    print(f"INCIDENT_NTP_SYNCHRONIZED={clock.strip() if clock.strip() in {'yes', 'no'} else 'unknown'}", flush=True)
    dialog.print_gateway_resource_status()
    dialog.print_gateway_java_status()
    print(f"INCIDENT_SCHEDULE={dialog.schedule_status()}", flush=True)
    ports = {str(port): dialog.api_listening(port) for port in (7497, 4001, 4002)}
    print(f"INCIDENT_LOCAL_API_SOCKETS={json.dumps(ports, sort_keys=True)}", flush=True)
    print(f"INCIDENT_JAVA_OUTBOUND_SOCKETS={json.dumps(socket_state_counts(), sort_keys=True)}", flush=True)
    text = capture_logs()
    findings = safe_findings(text)
    vendor_findings = vendor_log_findings()
    print(f"INCIDENT_VENDOR_LOG_FINDINGS={','.join(vendor_findings) or 'no_known_markers'}", flush=True)
    matches = list(re.finditer(r"(?im)^.*detected dialog entitled:.*(?:no title|untitled).*event=Opened.*$", text))
    if matches:
        component_hint = dialog.summarize_ocr(text[matches[-1].end():])
        print(f"INCIDENT_COMPONENT_HINTS={','.join(component_hint.hints) or 'none'}", flush=True)
    classification = runtime.classify_private_dialog(text)
    print(f"INCIDENT_LOG_FINDINGS={','.join(findings) or 'no_known_markers'}", flush=True)
    print(f"INCIDENT_LOGIN_EVIDENCE={dialog.login_evidence(text)}", flush=True)
    category = classification.stage if classification else "no_current_untitled_dialog"
    print(f"INCIDENT_AUTH_CATEGORY={category}", flush=True)
    if classification:
        print(f"INCIDENT_AUTH_REASON={classification.reason}", flush=True)

    # Capture the live modal before network probes, before the watchdog resumes.
    photo_status = "not_requested"
    telegram_status = "not_attempted"
    recipient = None
    if not args.preflight:
        try:
            token, chat_id = private.read_config()
            if private.private_chat_verified(token, chat_id):
                recipient = (token, chat_id)
            else:
                telegram_status = "destination_not_verified_private"
        except private.DiagnosticError as exc:
            telegram_status = str(exc)
        except Exception:
            telegram_status = "verification_failed_safely"
        if args.photo and recipient:
            try:
                if private.api_socket_open():
                    photo_status = "refused_api_socket_open"
                elif memory is None or memory < 128:
                    photo_status = "insufficient_memory"
                elif not all(shutil.which(tool) for tool in ("scrot", "tesseract", "xprop", "xwininfo", "xdotool")):
                    photo_status = "capture_tools_missing"
                else:
                    photo_status = (
                        "delivered_to_verified_private_chat"
                        if private.send_photo(*recipient, private.capture_verified_dialog())
                        else "delivery_not_verified"
                    )
            except private.DiagnosticError as exc:
                photo_status = str(exc)
            except Exception:
                photo_status = "capture_failed_safely"
        elif args.photo:
            photo_status = "destination_not_verified_private"
        if not any(ports.values()) and memory is not None and memory >= 128:
            if shutil.which("scrot") and shutil.which("tesseract"):
                sample = dialog.sample_dialog()
                print(f"INCIDENT_OCR_CATEGORY={sample.category}", flush=True)
                print(f"INCIDENT_OCR_HINTS={','.join(sample.hints) or 'none'}", flush=True)
    print(f"INCIDENT_PRIVATE_PHOTO={photo_status}", flush=True)
    network = connectivity()
    for label, status in sorted(network.items()):
        print(f"INCIDENT_NETWORK {label}={status}", flush=True)
    reachable = sum(network[f"{host}:4001"] == "reachable" for host in HOSTS)
    print(f"INCIDENT_BROKER_LOGIN_TCP_REACHABLE={reachable}/{len(HOSTS)}", flush=True)
    if recipient:
        try:
            evidence = ", ".join(sorted(set(findings + vendor_findings))) or "no known markers"
            message = (
                f"POMA DEV · Gateway recovery report\nStage: {args.stage}\n"
                f"Auth: {category}\nLog evidence: {evidence}\n"
                f"Broker TCP login hosts reachable: {reachable}/{len(HOSTS)}\n"
                f"API sockets: {ports}\nPrivate dialog: {photo_status}\n"
                "Full fixed-label report in the GitHub Actions recovery job. Scheduled trading remains gated."
            )
            result = private.call_telegram(recipient[0], "sendMessage", urlencode({
                "chat_id": recipient[1], "text": message, "protect_content": "true",
            }).encode(), "application/x-www-form-urlencoded")
            chat = result.get("chat", {})
            telegram_status = (
                "delivered_to_verified_private_chat" if chat.get("type") == "private"
                and str(chat.get("id")) == recipient[1] and isinstance(result.get("message_id"), int)
                else "delivery_not_verified"
            )
        except Exception:
            telegram_status = "delivery_failed_safely"
    print(f"INCIDENT_TELEGRAM_REPORT={telegram_status}", flush=True)
    print("GATEWAY_INCIDENT_REPORT=complete", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print("GATEWAY_INCIDENT_REPORT=failed_safely", flush=True)
        raise SystemExit(1) from None
