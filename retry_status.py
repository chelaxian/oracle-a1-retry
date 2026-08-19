"""Small, atomic status store shared by the retry worker and Telegram bot."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path


def _default() -> dict:
    return {
        "attempts": 0,
        "successes": 0,
        "failures": 0,
        "lastOutcome": "not_started",
        "lastMessage": "No OCI launch request has been made yet.",
        "updatedAt": None,
        "firstAttemptAt": None,
        "errorCounts": {},
    }


def load_status(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        merged = {**_default(), **value}
        if not isinstance(merged.get("errorCounts"), dict):
            merged["errorCounts"] = {}
        return merged
    except (FileNotFoundError, json.JSONDecodeError):
        return _default()


def _safe_message(message: str) -> str:
    message = re.sub(r"ocid1\.[A-Za-z0-9._-]+", "OCID_REDACTED", message)
    return message[:1500]


def record_attempt(
    path: Path,
    *,
    outcome: str,
    message: str | None = None,
    increment_attempt: bool = False,
    increment_success: bool = False,
    increment_failure: bool = False,
    error_code: str | None = None,
) -> None:
    data = load_status(path)
    if increment_attempt:
        data["attempts"] += 1
        if not data.get("firstAttemptAt"):
            data["firstAttemptAt"] = datetime.now(timezone.utc).isoformat()
    if increment_success:
        data["successes"] += 1
    if increment_failure:
        data["failures"] += 1
    if error_code:
        counts = data.setdefault("errorCounts", {})
        counts[error_code] = counts.get(error_code, 0) + 1
    data["lastOutcome"] = outcome
    if message:
        data["lastMessage"] = _safe_message(message)
    data["updatedAt"] = datetime.now(timezone.utc).isoformat()
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)

