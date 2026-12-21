#!/usr/bin/env python3
"""Opt-in DEV recovery diagnostic: send a verified dialog crop to a private Telegram chat.

No screenshot, OCR text, window title, credentials, recipient or API response is
printed. This is intentionally fail-closed; an unknown/unsafe capture is not sent.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

ENV_FILE = Path("/opt/poma/.env")
DISPLAY_ENV = {**os.environ, "DISPLAY": ":99", "OMP_THREAD_LIMIT": "1"}
SENSITIVE_TEXT = re.compile(
    r"\b(?:passwords?|passcodes?|passphrase|user\s*names?|login\s*(?:id|name)|credentials?|"
    r"otp|pin|qr\s*code|barcode|challenge|verification|security\s*code|"
    r"one[- ]time|two[- ]factor|second[- ]factor|2fa|ib\s*key|mobile\s*(?:app|approval|authentication)|"
    r"approve|authenticat(?:e|ing|ion)|security\s*device|sign\s*in|secret|token|"
    r"net\s*liquidation|cash\s*balance|buying\s*power|(?:paper|live)\s+log\s*in)\b|"
    r"\b(?:DU|U)\d{5,12}\b|\b\d{4,}\b|[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.I,
)
MAX_IMAGE_BYTES = 2 * 1024 * 1024


class DiagnosticError(Exception):
    """Only fixed status labels may be supplied to this exception."""


class Modal(NamedTuple):
    window_id: str
    width: int
    height: int


def read_config(path: Path = ENV_FILE) -> tuple[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        match = re.fullmatch(r"\s*(TRADING_MODE|TELEGRAM_BOT_TOKEN|TELEGRAM_CHAT_ID)\s*=\s*(.*?)\s*", line)
        if match:
            value = match.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[match.group(1)] = value
    if values.get("TRADING_MODE") != "paper":
        raise DiagnosticError("refused_non_paper_environment")
    token = values.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = values.get("TELEGRAM_CHAT_ID", "")
    # A private user chat has a positive numeric ID. Verify its actual type with getChat too.
    if not re.fullmatch(r"[1-9]\d{4,19}:[A-Za-z0-9_-]{20,100}", token):
        raise DiagnosticError("telegram_config_unavailable")
    if not re.fullmatch(r"[1-9]\d{0,18}", chat_id):
        raise DiagnosticError("telegram_destination_not_private_numeric")
    return token, chat_id


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def call_telegram(token: str, method: str, payload: bytes, content_type: str) -> dict:
    # Never propagate network exception text, since URLs contain the bot token.
    req = Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=payload,
        headers={"Content-Type": content_type},
        method="POST",
    )
    try:
        with build_opener(NoRedirect()).open(req, timeout=20) as response:
            data = json.loads(response.read(65536))
        if isinstance(data, dict) and data.get("ok") is True and isinstance(data.get("result"), dict):
            return data["result"]
    except (OSError, ValueError):
        pass
    raise DiagnosticError("telegram_request_not_verified")


def private_chat_verified(token: str, chat_id: str) -> bool:
    chat = call_telegram(
        token, "getChat", urlencode({"chat_id": chat_id}).encode(), "application/x-www-form-urlencoded",
    )
    return chat.get("type") == "private" and str(chat.get("id")) == chat_id


def send_photo(token: str, chat_id: str, photo: bytes) -> bool:
    """One attempt only; do not retry a potentially successful message."""
    boundary = f"poma-{secrets.token_hex(16)}"
    pieces = []
    for key, value in (
        ("chat_id", chat_id),
        ("caption", "POMA DEV · opt-in Gateway diagnostic. Verified Gateway dialog only; do not share credentials."),
        ("protect_content", "true"),
    ):
        pieces.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    pieces.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="gateway-dialog.png"\r\n'
        "Content-Type: image/png\r\n\r\n".encode(),
    )
    pieces.extend((photo, f"\r\n--{boundary}--\r\n".encode()))
    message = call_telegram(token, "sendPhoto", b"".join(pieces), f"multipart/form-data; boundary={boundary}")
    chat = message.get("chat", {})
    return isinstance(chat, dict) and chat.get("type") == "private" and str(chat.get("id")) == chat_id


def send_notice(token: str, chat_id: str, reason: str) -> bool:
    # A fixed failure label is useful even when privacy guards refuse a photo.
    message = call_telegram(
        token, "sendMessage", urlencode({
            "chat_id": chat_id,
            "text": "POMA DEV · Gateway diagnostic photo withheld: " + reason +
                    ". Check the DEV Reconcile Diagnostics run for more details.",
            "protect_content": "true",
        }).encode(), "application/x-www-form-urlencoded",
    )
    chat = message.get("chat", {})
    return isinstance(chat, dict) and chat.get("type") == "private" and str(chat.get("id")) == chat_id


def x_output(args: list[str]) -> str:
    result = subprocess.run(
        args, env=DISPLAY_ENV, capture_output=True, text=True, errors="replace", timeout=5, check=False,
    )
    return result.stdout if result.returncode == 0 else ""


def active_window() -> str | None:
    match = re.search(r"window id # (0x[0-9a-f]+)\b", x_output(["xprop", "-root", "_NET_ACTIVE_WINDOW"]), re.I)
    return match.group(1).lower() if match and int(match.group(1), 16) else None


def gateway_pid_verified(properties: str) -> bool:
    match = re.search(r"(?m)^_NET_WM_PID\(CARDINAL\)\s*=\s*(\d+)\s*$", properties)
    if not match:
        return False
    try:
        args = (Path("/proc") / match.group(1) / "cmdline").read_bytes().split(b"\0")
        return b"ibcalpha.ibc.IbcGateway" in args
    except OSError:
        return False


def input_focus() -> str | None:
    # Fluxbox's EWMH active window can be stale. Ask X for the focused client.
    value = x_output(["xdotool", "getwindowfocus"]).strip()
    if re.fullmatch(r"\d+", value) and int(value) > 0:
        return hex(int(value))
    return None


def referenced_window(properties: str, key: str) -> str | None:
    match = re.search(
        rf"(?m)^{re.escape(key)}\(WINDOW\): window id # (0x[0-9a-f]+)\b", properties, re.I,
    )
    return match.group(1) if match and int(match.group(1), 16) else None


def verified_modal() -> Modal:
    # scrot -u captures the actual X input focus. Never use a background window
    # or fall back to desktop/root capture for delivery.
    window_id = input_focus()
    if not window_id:
        raise DiagnosticError("no_verified_input_focus")
    props = x_output([
        "xprop", "-id", window_id, "_NET_WM_WINDOW_TYPE", "_NET_WM_STATE",
        "WM_TRANSIENT_FOR", "WM_CLIENT_LEADER", "_NET_WM_PID", "WM_CLASS",
    ])
    transient = referenced_window(props, "WM_TRANSIENT_FOR")
    leader = referenced_window(props, "WM_CLIENT_LEADER")
    direct_owner = gateway_pid_verified(props)
    transient_owner = bool(
        transient and transient != window_id
        and gateway_pid_verified(x_output(["xprop", "-id", transient, "_NET_WM_PID"]))
    )
    leader_owner = bool(
        leader and leader != window_id
        and gateway_pid_verified(x_output(["xprop", "-id", leader, "_NET_WM_PID"]))
    )
    owner = direct_owner or transient_owner or leader_owner
    typed_dialog = "_NET_WM_WINDOW_TYPE_DIALOG" in props or "_NET_WM_STATE_MODAL" in props
    # Java XDialogPeer can omit WM_TRANSIENT_FOR/EWMH modal metadata. Require
    # a positive Java dialog class, verified Gateway ownership and actual focus.
    java_dialog = bool(re.search(r'(?m)^WM_CLASS\(STRING\).*\bsun-awt-X11-XDialogPeer\b', props))
    active_matches = active_window() == window_id
    # ICCCM WM_TRANSIENT_FOR is itself a dialog/secondary-window marker.
    # Our DEV Gateway publishes it on its untitled auth popup but omits EWMH
    # type/state and Java XDialogPeer class. Accept that path only with two
    # matching focus signals AND a verified Gateway owner on the window,
    # its transient parent, or its ICCCM client leader.
    verified_transient = bool(
        transient and transient != window_id and active_matches and owner
    )
    print(
        "gateway_focus_metadata="
        f"active_matches:{active_matches},"
        f"dialog_type:{typed_dialog},transient:{bool(transient)},"
        f"java_dialog_peer:{java_dialog},gateway_owner:{owner},"
        f"direct_owner:{direct_owner},transient_owner:{transient_owner},"
        f"leader_owner:{leader_owner},verified_transient:{verified_transient}",
        flush=True,
    )
    if not owner:
        raise DiagnosticError("focused_window_owner_not_verified_gateway")
    if not (typed_dialog or java_dialog or verified_transient):
        raise DiagnosticError("focused_window_not_verified_modal")
    info = x_output(["xwininfo", "-id", window_id])
    width = re.search(r"(?m)^\s*Width:\s*(\d+)\s*$", info)
    height = re.search(r"(?m)^\s*Height:\s*(\d+)\s*$", info)
    if not width or not height or "Map State: IsViewable" not in info:
        raise DiagnosticError("focused_modal_geometry_unavailable")
    w, h = int(width.group(1)), int(height.group(1))
    print(f"gateway_focus_geometry={w}x{h}", flush=True)
    if not (100 <= w <= 1000 and 50 <= h <= 800):
        raise DiagnosticError("focused_modal_size_out_of_bounds")
    return Modal(window_id, w, h)


def api_socket_open() -> bool:
    for port in (7497, 4001, 4002):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            continue
    return False


def png_dimensions(photo: bytes) -> tuple[int, int] | None:
    if len(photo) < 24 or photo[:8] != b"\x89PNG\r\n\x1a\n" or photo[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", photo[16:24])


def safe_ocr_text(text: str) -> bool:
    # Require meaningful text, not a blank or failed capture. OCR is a guard, not a
    # guarantee; the recipient explicitly opted in and the actual modal is verified.
    return len(re.findall(r"\b[a-zA-Z]{2,}\b", text)) >= 4 and not SENSITIVE_TEXT.search(text)


def capture_verified_dialog() -> bytes:
    modal = verified_modal()
    with tempfile.TemporaryDirectory(prefix="poma-private-dialog-") as directory:
        path = Path(directory) / "dialog.png"
        result = subprocess.run(
            ["scrot", "-z", "-u", str(path)], env=DISPLAY_ENV, capture_output=True, timeout=10, check=False,
        )
        if result.returncode != 0 or not path.is_file():
            raise DiagnosticError("focused_modal_capture_failed")
        # Check identity and exact crop dimensions; a focus change or accidental full
        # screen capture must not be sent. Never use a whole-display fallback here.
        if verified_modal() != modal:
            raise DiagnosticError("focused_modal_changed_during_capture")
        photo = path.read_bytes()
        if len(photo) > MAX_IMAGE_BYTES or png_dimensions(photo) != (modal.width, modal.height):
            raise DiagnosticError("focused_modal_crop_not_verified")
        for psm in ("6", "11"):
            ocr = subprocess.run(
                ["tesseract", str(path), "stdout", "-l", "eng", "--psm", psm],
                env=DISPLAY_ENV, capture_output=True, text=True, errors="replace", timeout=20, check=False,
            )
            if ocr.returncode != 0 or len(re.findall(r"\b[a-zA-Z]{2,}\b", ocr.stdout)) < 4:
                raise DiagnosticError("modal_ocr_unreadable")
            if not safe_ocr_text(ocr.stdout):
                raise DiagnosticError("modal_ocr_sensitive")
        if verified_modal() != modal or api_socket_open():
            raise DiagnosticError("gateway_state_changed_before_delivery")
        return photo


def report_notice(recipient: tuple[str, str] | None, reason: str) -> None:
    if not recipient:
        return
    try:
        delivered = send_notice(*recipient, reason)
    except Exception:  # Never expose API URLs or response bodies on notification failure.
        delivered = False
    print(
        "GATEWAY_PRIVATE_DIALOG_NOTICE=" +
        ("delivered_to_verified_private_chat" if delivered else "delivery_not_verified"),
        flush=True,
    )


def main() -> int:
    verified_recipient = None
    photo_send_started = False
    try:
        if socket.gethostname().split(".")[0] != "poma-dev-free-tier":
            raise DiagnosticError("refused_non_dev_host")
        token, chat_id = read_config()
        if not private_chat_verified(token, chat_id):
            raise DiagnosticError("telegram_destination_not_verified_private")
        verified_recipient = (token, chat_id)
        if not all(shutil.which(tool) for tool in ("scrot", "tesseract", "xprop", "xwininfo", "xdotool")):
            raise DiagnosticError("dialog_tools_missing_enable_install_ocr_tools")
        if api_socket_open():
            raise DiagnosticError("refused_api_socket_open")
        photo = capture_verified_dialog()
        photo_send_started = True
        if not send_photo(token, chat_id, photo):
            raise DiagnosticError("telegram_delivery_not_verified")
        print("GATEWAY_PRIVATE_DIALOG=delivered_to_verified_private_chat", flush=True)
        return 0
    except DiagnosticError as exc:
        print(f"GATEWAY_PRIVATE_DIALOG={exc}", flush=True)
        # Only one delivery attempt. A withheld photo is replaced by a fixed
        # notice, but an ambiguous sendPhoto response is never retried.
        if not photo_send_started:
            report_notice(verified_recipient, str(exc))
    except Exception:  # Never expose an API URL, screenshot, or arbitrary subprocess output.
        print("GATEWAY_PRIVATE_DIALOG=diagnostic_failed_safely", flush=True)
        if not photo_send_started:
            report_notice(verified_recipient, "diagnostic_failed_safely")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
