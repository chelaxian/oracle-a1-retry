"""Long-polling Telegram bot exposing a protected /status command."""

from __future__ import annotations

import os
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

from retry_status import load_status


load_dotenv("oci.env")
RUNTIME_DIR = Path(os.getenv("RUNTIME_DIR", ".")).resolve()
STATUS_FILE = Path(os.getenv("RETRY_STATUS_FILE", RUNTIME_DIR / "retry-status.json"))
TOKEN_FILE = Path(os.getenv("TELEGRAM_BOT_TOKEN_FILE", RUNTIME_DIR / "telegram_bot_token"))
ALLOWED_CHAT_IDS = {
    value.strip() for value in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if value.strip()
}


def send_message(base_url: str, chat_id: int, text: str) -> None:
    requests.post(f"{base_url}/sendMessage", json={"chat_id": chat_id, "text": text}, timeout=30).raise_for_status()


def format_status() -> str:
    status = load_status(STATUS_FILE)
    return (
        "OCI A1 retry status\n"
        f"Requests: {status['attempts']}\n"
        f"Successful: {status['successes']}\n"
        f"Failed: {status['failures']}\n"
        f"Last outcome: {status['lastOutcome']}\n"
        f"Updated (UTC): {status['updatedAt'] or 'never'}\n\n"
        f"Last response:\n{status['lastMessage']}"
    )


def main() -> None:
    token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError("Telegram bot token file is empty")
    base_url = f"https://api.telegram.org/bot{token}"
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
                    send_message(base_url, chat_id, f"Your chat ID: {chat_id}. Add it to TELEGRAM_ALLOWED_CHAT_IDS to enable /status.")
                elif text.startswith("/status"):
                    if str(chat_id) not in ALLOWED_CHAT_IDS:
                        send_message(base_url, chat_id, "Access denied. Send /id, then add that ID to TELEGRAM_ALLOWED_CHAT_IDS.")
                    else:
                        send_message(base_url, chat_id, format_status())
        except requests.RequestException:
            time.sleep(10)


if __name__ == "__main__":
    main()
