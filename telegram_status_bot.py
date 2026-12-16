"""Long-polling Telegram bot exposing a protected multi-country /status command.

Countries are auto-discovered from RUNTIME_ROOT/<country>/retry-status.json.
Missing countries (not deployed yet) are skipped without raising errors.

Also exposes /restart and /reset to control the adaptive polling interval
used by each country's retry worker (see retry_status.py):
  /restart <country|all> - restarts only the systemd retry service(s),
      preserving the learned adaptive interval and safe-minimum floor.
  /reset <country|all>   - clears the learned interval and safe-minimum floor
      back to the default WITHOUT restarting the service; takes effect on the
      worker's next retryable-error cycle.
"""

from __future__ import annotations

import html
import os
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

from oci_inventory import get_instance_inventory
from retry_status import (
    load_status,
    mark_arm_notification_sent,
    pending_arm_notification,
    reset_wait_state,
)

RUNTIME_ROOT = Path(os.getenv("RUNTIME_ROOT", "/opt/oracle-instance-retry/runtime")).resolve()
load_dotenv(RUNTIME_ROOT / "telegram.env")
TOKEN_FILE = Path(os.getenv("TELEGRAM_BOT_TOKEN_FILE", RUNTIME_ROOT / "telegram_bot_token"))
ALLOWED_CHAT_IDS = {
    value.strip() for value in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if value.strip()
}
DAILY_SUMMARY_HOUR_UTC = int(os.getenv("DAILY_SUMMARY_HOUR_UTC", "6").strip() or "6")
DEFAULT_WAIT_SECS = int(os.getenv("REQUEST_WAIT_TIME_SECS", "60").strip() or "60")
RETRY_SERVICE_TEMPLATE = os.getenv("RETRY_SERVICE_TEMPLATE", "oracle-instance-retry@{country}.service")

MSK = timezone(timedelta(hours=3))

KNOWN_COUNTRY_ORDER = ["uk", "it", "fr", "uae"]

COUNTRY_LABELS = {
    "uk": "\U0001F1EC\U0001F1E7 UK (London)",
    "it": "\U0001F1EE\U0001F1F9 IT (Milan)",
    "fr": "\U0001F1EB\U0001F1F7 FR",
    "uae": "\U0001F1E6\U0001F1EA UAE",
}

OUTCOME_ICONS = {
    "success": "\u2705",
    "failure": "\u274C",
    "attempting": "\u23F3",
    "not_started": "\u26AA",
}
NOTIFICATION_LOCK = threading.Lock()


def send_message(base_url: str, chat_id: int, text: str) -> None:
    requests.post(
        f"{base_url}/sendMessage",
        json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
        timeout=30,
    ).raise_for_status()


def discover_countries() -> list[str]:
    if not RUNTIME_ROOT.is_dir():
        return []
    found = {
        entry.name.lower()
        for entry in RUNTIME_ROOT.iterdir()
        if entry.is_dir() and (entry / "retry-status.json").is_file() and not (entry / ".retry-disabled").exists()
    }
    ordered = [c for c in KNOWN_COUNTRY_ORDER if c in found]
    ordered += sorted(found - set(ordered))
    return ordered


def _to_msk(iso_value: str | None) -> str:
    if not iso_value:
        return "\u043D\u0438\u043A\u043E\u0433\u0434\u0430"
    try:
        dt = datetime.fromisoformat(iso_value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_msk = dt.astimezone(MSK)
        return dt_msk.strftime("%Y-%m-%d %H:%M:%S \u041C\u0421\u041A")
    except ValueError:
        return html.escape(iso_value)


def _days_running(status: dict) -> str:
    started = status.get("firstAttemptAt")
    if not started:
        return "\u2014"
    try:
        started_dt = datetime.fromisoformat(started)
    except ValueError:
        return "\u2014"
    delta = datetime.now(timezone.utc) - started_dt
    days = delta.days
    if days < 1:
        hours = int(delta.total_seconds() // 3600)
        if hours:
            return f"{hours} \u0447"
        return "\u043C\u0435\u043D\u044C\u0448\u0435 \u0447\u0430\u0441\u0430"
    return f"{days} \u0434\u043D"


def _error_counts_block(status: dict) -> str:
    counts = status.get("errorCounts") or {}
    if not counts:
        return ""
    ordered = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    lines = "\n".join(
        f"  \u2022 <code>{html.escape(code)}</code>: <b>{count}</b>"
        for code, count in ordered
    )
    return f"\U0001F4CB \u041E\u0448\u0438\u0431\u043A\u0438 \u043F\u043E \u0442\u0438\u043F\u0430\u043C:\n{lines}\n"


def _wait_state_block(status: dict) -> str:
    wait_state = status.get("waitState")
    if not isinstance(wait_state, dict):
        return ""
    current = wait_state.get("waitSecs")
    safe_min = wait_state.get("safeMinWaitSecs")
    line = f"\u2699\uFE0F \u0418\u043D\u0442\u0435\u0440\u0432\u0430\u043B \u043E\u043F\u0440\u043E\u0441\u0430: <b>{current} \u0441\u0435\u043A</b>"
    if safe_min is not None:
        line += f" (\u0431\u0435\u0437\u043E\u043F\u0430\u0441\u043D\u044B\u0439 \u043C\u0438\u043D\u0438\u043C\u0443\u043C: <b>{safe_min} \u0441\u0435\u043A</b>)"
    return line + "\n"


def _instance_inventory_block(country: str) -> str:
    """Fetch a fresh, read-only OCI inventory for the requested country."""
    try:
        inventory = get_instance_inventory(RUNTIME_ROOT / country)
    except Exception as exc:
        # A temporary OCI/API problem must not prevent the rest of /status.
        return (
            f"\U0001F5A5\ufe0f \u0412\u041c \u0432 \u0430\u043a\u043a\u0430\u0443\u043d\u0442\u0435: <code>"
            f"\u043d\u0435 \u0443\u0434\u0430\u043b\u043e\u0441\u044c \u043f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c ({html.escape(type(exc).__name__)})</code>\n"
        )
    arm_states = ", ".join(inventory["armStates"]) or "\u043d\u0435\u0442"
    return (
        f"\U0001F5A5\ufe0f \u0412\u041c \u0432 \u0430\u043a\u043a\u0430\u0443\u043d\u0442\u0435: <b>{inventory['total']}</b>"
        f" \u00b7 A1: <b>{inventory['arm']}</b> (<code>{html.escape(arm_states)}</code>)\n"
    )


def _detected_arm_block(status: dict) -> str:
    arm = status.get("armInstance")
    if not isinstance(arm, dict):
        return ""
    name = html.escape(str(arm.get("displayName") or "A1 instance"))
    state = html.escape(str(arm.get("lifecycleState") or "UNKNOWN"))
    return f"\U0001F680 <b>A1 \u043e\u0431\u043d\u0430\u0440\u0443\u0436\u0435\u043d\u0430:</b> <code>{name}</code> \u00b7 <code>{state}</code>\n"


def _country_block(country: str) -> str:
    status_file = RUNTIME_ROOT / country / "retry-status.json"
    status = load_status(status_file)
    label = COUNTRY_LABELS.get(country, country.upper())
    icon = OUTCOME_ICONS.get(status["lastOutcome"], "\u2753")
    updated = _to_msk(status["updatedAt"])
    last_message = html.escape((status["lastMessage"] or "")[:500])
    days = _days_running(status)
    error_counts = _error_counts_block(status)
    wait_block = _wait_state_block(status)
    inventory_block = _instance_inventory_block(country)
    return (
        f"<b>{label}</b>\n"
        f"{icon} \u0421\u0442\u0430\u0442\u0443\u0441: <code>{html.escape(status['lastOutcome'])}</code>\n"
        f"\u23F1 \u0412\u044B\u043F\u043E\u043B\u043D\u044F\u0435\u0442\u0441\u044F: <b>{days}</b>\n"
        f"\U0001F501 \u0417\u0430\u043F\u0440\u043E\u0441\u043E\u0432: <b>{status['attempts']}</b>\n"
        f"\u2705 \u0423\u0441\u043F\u0435\u0448\u043D\u044B\u0445: <b>{status['successes']}</b>\n"
        f"\u274C \u041D\u0435\u0443\u0441\u043F\u0435\u0448\u043D\u044B\u0445: <b>{status['failures']}</b>\n"
        f"{inventory_block}"
        f"{_detected_arm_block(status)}"
        f"{wait_block}"
        f"{error_counts}"
        f"\U0001F553 \u041E\u0431\u043D\u043E\u0432\u043B\u0435\u043D\u043E (\u041C\u0421\u041A): <code>{updated}</code>\n"
        f"\U0001F4AC \u041F\u043E\u0441\u043B\u0435\u0434\u043D\u0438\u0439 \u043E\u0442\u0432\u0435\u0442:\n"
        f"<pre>{last_message}</pre>"
    )


def format_status(requested: str) -> str:
    countries = discover_countries()
    if not countries:
        return "\u26A0\uFE0F \u041D\u0438 \u043E\u0434\u043D\u043E\u0433\u043E \u0441\u043A\u0440\u0438\u043F\u0442\u0430 \u0435\u0449\u0451 \u043D\u0435 \u0440\u0430\u0437\u0432\u0451\u0440\u043D\u0443\u0442\u043E."

    requested = requested.lower().strip()
    if requested in ("", "all"):
        blocks = [_country_block(c) for c in countries]
        header = "\U0001F4CA <b>OCI A1 retry \u2014 \u0432\u0441\u0435 \u0441\u0442\u0440\u0430\u043D\u044B</b>"
        sep = "\n" + ("\u2015" * 20) + "\n"
        return header + sep + sep.join(blocks)

    if requested not in countries:
        available = ", ".join(f"<code>{c}</code>" for c in countries) or "\u043D\u0435\u0442 \u0440\u0430\u0437\u0432\u0451\u0440\u043D\u0443\u0442\u044B\u0445 \u0441\u043A\u0440\u0438\u043F\u0442\u043E\u0432"
        return (
            f"\u26A0\uFE0F \u0421\u043A\u0440\u0438\u043F\u0442 <code>{html.escape(requested)}</code> \u043D\u0435 \u043D\u0430\u0439\u0434\u0435\u043D \u0438\u043B\u0438 \u0435\u0449\u0451 \u043D\u0435 \u0440\u0430\u0437\u0432\u0451\u0440\u043D\u0443\u0442.\n"
            f"\u0414\u043E\u0441\u0442\u0443\u043F\u043D\u044B: {available}"
        )

    header = "\U0001F4CA <b>OCI A1 retry status</b>"
    sep = "\n" + ("\u2015" * 20) + "\n"
    return header + sep + _country_block(requested)


def _resolve_targets(arg: str) -> tuple[list[str], str | None]:
    """Resolve a /restart or /reset argument to a list of country codes.

    Returns (countries, error_message). error_message is set (and countries
    is empty) when the argument does not match any known/deployed country.
    """
    countries = discover_countries()
    arg = arg.lower().strip()
    if arg in ("", "all"):
        return countries, None
    if arg in countries:
        return [arg], None
    available = ", ".join(f"<code>{c}</code>" for c in countries) or "\u043D\u0435\u0442 \u0440\u0430\u0437\u0432\u0451\u0440\u043D\u0443\u0442\u044B\u0445 \u0441\u043A\u0440\u0438\u043F\u0442\u043E\u0432"
    return [], (
        f"\u26A0\uFE0F \u0421\u043A\u0440\u0438\u043F\u0442 <code>{html.escape(arg)}</code> \u043D\u0435 \u043D\u0430\u0439\u0434\u0435\u043D \u0438\u043B\u0438 \u0435\u0449\u0451 \u043D\u0435 \u0440\u0430\u0437\u0432\u0451\u0440\u043D\u0443\u0442.\n"
        f"\u0414\u043E\u0441\u0442\u0443\u043F\u043D\u044B: {available}"
    )


def handle_reset(arg: str) -> str:
    countries, error = _resolve_targets(arg)
    if error:
        return error
    lines = []
    for country in countries:
        status_file = RUNTIME_ROOT / country / "retry-status.json"
        new_wait = reset_wait_state(status_file, DEFAULT_WAIT_SECS)
        label = COUNTRY_LABELS.get(country, country.upper())
        lines.append(f"{label}: \u0438\u043D\u0442\u0435\u0440\u0432\u0430\u043B \u0438 safe-minimum \u0441\u0431\u0440\u043E\u0448\u0435\u043D\u044B \u0434\u043E <b>{new_wait} \u0441\u0435\u043A</b>")
    header = "\U0001F504 <b>\u041F\u043E\u043B\u043D\u044B\u0439 \u0441\u0431\u0440\u043E\u0441 \u0438\u043D\u0442\u0435\u0440\u0432\u0430\u043B\u0430 \u043E\u043F\u0440\u043E\u0441\u0430</b>\n\n"
    return header + "\n".join(lines)


def handle_restart(arg: str) -> str:
    countries, error = _resolve_targets(arg)
    if error:
        return error
    lines = []
    for country in countries:
        service_name = RETRY_SERVICE_TEMPLATE.format(country=country)
        label = COUNTRY_LABELS.get(country, country.upper())
        try:
            result = subprocess.run(
                ["systemctl", "restart", service_name],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if result.returncode == 0:
                lines.append(
                    f"{label}: \u2705 \u0441\u0435\u0440\u0432\u0438\u0441 \u043F\u0435\u0440\u0435\u0437\u0430\u043F\u0443\u0449\u0435\u043D, \u0440\u0430\u0441\u0447\u0451\u0442\u043D\u044B\u0439 \u0438\u043D\u0442\u0435\u0440\u0432\u0430\u043B \u0441\u043E\u0445\u0440\u0430\u043D\u0451\u043D"
                )
            else:
                err = html.escape((result.stderr or result.stdout or "unknown error")[:300])
                lines.append(f"{label}: \u274C \u043E\u0448\u0438\u0431\u043A\u0430 \u043F\u0435\u0440\u0435\u0437\u0430\u043F\u0443\u0441\u043A\u0430: <code>{err}</code>")
        except (subprocess.SubprocessError, OSError) as exc:
            lines.append(f"{label}: \u274C \u043E\u0448\u0438\u0431\u043A\u0430 \u043F\u0435\u0440\u0435\u0437\u0430\u043F\u0443\u0441\u043A\u0430: <code>{html.escape(str(exc))}</code>")
    header = "\U0001F501 <b>\u041F\u0435\u0440\u0435\u0437\u0430\u043F\u0443\u0441\u043A \u0441\u0435\u0440\u0432\u0438\u0441\u0430(\u043E\u0432)</b>\n\n"
    return header + "\n".join(lines)


def send_pending_arm_notifications(base_url: str) -> None:
    """Deliver one alert per detected A1 instance to the allowlisted chats."""
    if not ALLOWED_CHAT_IDS:
        return
    with NOTIFICATION_LOCK:
        for country in discover_countries():
            status_file = RUNTIME_ROOT / country / "retry-status.json"
            arm = pending_arm_notification(status_file)
            if not arm:
                continue
            label = COUNTRY_LABELS.get(country, country.upper())
            message = (
                "\U0001F680 <b>OCI A1 \u0412\u041c \u043e\u0431\u043d\u0430\u0440\u0443\u0436\u0435\u043d\u0430</b>\n\n"
                f"<b>{label}</b>\n"
                f"\U0001F4BB \u0418\u043c\u044f: <code>{html.escape(str(arm['displayName']))}</code>\n"
                f"\U0001F7E2 \u0421\u0442\u0430\u0442\u0443\u0441: <code>{html.escape(str(arm['lifecycleState']))}</code>\n"
                "\n\u0420\u0435\u0442\u0440\u0430\u0438 \u0434\u043b\u044f \u044d\u0442\u043e\u0439 \u0441\u0442\u0440\u0430\u043d\u044b \u043e\u0441\u0442\u0430\u043d\u043e\u0432\u043b\u0435\u043d\u044b."
            )
            delivered = False
            for chat_id in ALLOWED_CHAT_IDS:
                try:
                    send_message(base_url, int(chat_id), message)
                    delivered = True
                except (requests.RequestException, ValueError):
                    pass
            if delivered:
                mark_arm_notification_sent(status_file, arm["id"])


def _arm_notification_loop(base_url: str) -> None:
    while True:
        try:
            send_pending_arm_notifications(base_url)
        except Exception:
            pass
        time.sleep(30)


def _daily_summary_loop(base_url: str) -> None:
    last_sent_date = None
    while True:
        try:
            now = datetime.now(timezone.utc)
            if now.hour == DAILY_SUMMARY_HOUR_UTC and now.date() != last_sent_date:
                message = "\U0001F4C5 \u0415\u0436\u0435\u0434\u043D\u0435\u0432\u043D\u0430\u044F \u0441\u0432\u043E\u0434\u043A\u0430\n\n" + format_status("all")
                for chat_id in ALLOWED_CHAT_IDS:
                    try:
                        send_message(base_url, int(chat_id), message)
                    except (requests.RequestException, ValueError):
                        pass
                last_sent_date = now.date()
        except Exception:
            pass
        time.sleep(60)


def main() -> None:
    token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError("Telegram bot token file is empty")
    base_url = f"https://api.telegram.org/bot{token}"

    summary_thread = threading.Thread(target=_daily_summary_loop, args=(base_url,), daemon=True)
    summary_thread.start()
    notification_thread = threading.Thread(
        target=_arm_notification_loop, args=(base_url,), daemon=True
    )
    notification_thread.start()

    offset = None
    while True:
        try:
            response = requests.get(
                f"{base_url}/getUpdates",
                params={"timeout": 30, "offset": offset},
                timeout=45,
            )
            response.raise_for_status()
            for update in response.json().get("result", []):
                offset = update["update_id"] + 1
                message = update.get("message") or {}
                chat = message.get("chat") or {}
                chat_id = chat.get("id")
                text = (message.get("text") or "").strip()
                if not chat_id:
                    continue
                if text.startswith("/id") or text.startswith("/start"):
                    send_message(
                        base_url,
                        chat_id,
                        f"Your chat ID: <code>{chat_id}</code>. Add it to TELEGRAM_ALLOWED_CHAT_IDS to enable /status.",
                    )
                elif text.startswith("/status"):
                    if str(chat_id) not in ALLOWED_CHAT_IDS:
                        send_message(base_url, chat_id, "\u26D4 Access denied. Send /id, then add that ID to TELEGRAM_ALLOWED_CHAT_IDS.")
                    else:
                        parts = text.split(maxsplit=1)
                        arg = parts[1].strip() if len(parts) > 1 else "all"
                        send_message(base_url, chat_id, format_status(arg))
                elif text.startswith("/restart"):
                    if str(chat_id) not in ALLOWED_CHAT_IDS:
                        send_message(base_url, chat_id, "\u26D4 Access denied. Send /id, then add that ID to TELEGRAM_ALLOWED_CHAT_IDS.")
                    else:
                        parts = text.split(maxsplit=1)
                        arg = parts[1].strip() if len(parts) > 1 else "all"
                        send_message(base_url, chat_id, handle_restart(arg))
                elif text.startswith("/reset"):
                    if str(chat_id) not in ALLOWED_CHAT_IDS:
                        send_message(base_url, chat_id, "\u26D4 Access denied. Send /id, then add that ID to TELEGRAM_ALLOWED_CHAT_IDS.")
                    else:
                        parts = text.split(maxsplit=1)
                        arg = parts[1].strip() if len(parts) > 1 else "all"
                        send_message(base_url, chat_id, handle_reset(arg))
        except requests.RequestException:
            time.sleep(10)


if __name__ == "__main__":
    main()
