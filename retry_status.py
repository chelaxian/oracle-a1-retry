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
        "waitState": None,
        "armInstance": None,
    }


def _default_wait_state(default_wait: int) -> dict:
    return {
        "waitSecs": default_wait,
        "lastStableWaitSecs": default_wait,
        "cleanStreak": 0,
        "safeMinWaitSecs": None,
    }


def load_status(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        merged = {**_default(), **value}
        if not isinstance(merged.get("errorCounts"), dict):
            merged["errorCounts"] = {}
        if not isinstance(merged.get("waitState"), dict):
            merged["waitState"] = None
        return merged
    except (FileNotFoundError, json.JSONDecodeError):
        return _default()


def _atomic_write(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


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
    _atomic_write(path, data)


def ensure_wait_state(path: Path, default_wait: int) -> None:
    """Create the adaptive-wait state with defaults if it does not exist yet.

    Never overwrites an existing state, so previously learned values
    (including the measured safe-minimum floor) survive process restarts.
    """
    data = load_status(path)
    if not isinstance(data.get("waitState"), dict):
        data["waitState"] = _default_wait_state(default_wait)
        _atomic_write(path, data)


def get_wait_secs(path: Path, default_wait: int) -> int:
    data = load_status(path)
    wait_state = data.get("waitState")
    if not isinstance(wait_state, dict):
        return default_wait
    return int(wait_state.get("waitSecs", default_wait))


def adjust_wait_after_error(path: Path, error_code: str, default_wait: int) -> int:
    """Adaptively tune the polling interval based on the latest OCI error code.

    Rules:
      - On "TooManyRequests": the interval grows by 1 second. If this happened
        while probing a lower interval (i.e. the interval was just decreased
        after 3 clean responses), the previous, proven-safe interval is fixed
        forever as the measured safe minimum and the interval never drops
        below it again.
      - On any other retryable error (e.g. "InternalError: Out of host
        capacity") with 3 consecutive occurrences at the same interval and no
        TooManyRequests in between, the interval is nudged down by 1 second
        (but never below the measured safe minimum, if one is known).
    """
    data = load_status(path)
    wait_state = data.get("waitState")
    if not isinstance(wait_state, dict):
        wait_state = _default_wait_state(default_wait)

    code = (error_code or "").lower()
    is_rate_limited = "toomanyrequests" in code

    if is_rate_limited:
        if wait_state["waitSecs"] < wait_state["lastStableWaitSecs"]:
            floor_candidate = wait_state["lastStableWaitSecs"]
            current_floor = wait_state.get("safeMinWaitSecs")
            if current_floor is None or floor_candidate > current_floor:
                wait_state["safeMinWaitSecs"] = floor_candidate
        wait_state["waitSecs"] = wait_state["waitSecs"] + 1
        floor = wait_state.get("safeMinWaitSecs")
        if floor is not None and wait_state["waitSecs"] < floor:
            wait_state["waitSecs"] = floor
        wait_state["lastStableWaitSecs"] = wait_state["waitSecs"]
        wait_state["cleanStreak"] = 0
    else:
        wait_state["cleanStreak"] = wait_state.get("cleanStreak", 0) + 1
        if wait_state["cleanStreak"] >= 3:
            candidate = wait_state["waitSecs"] - 1
            floor = wait_state.get("safeMinWaitSecs")
            if candidate >= 1 and (floor is None or candidate >= floor):
                wait_state["lastStableWaitSecs"] = wait_state["waitSecs"]
                wait_state["waitSecs"] = candidate
            wait_state["cleanStreak"] = 0

    data["waitState"] = wait_state
    _atomic_write(path, data)
    return wait_state["waitSecs"]


def reset_wait_state(path: Path, default_wait: int) -> int:
    """Forget adaptive tuning and reset it to the configured default.

    This is intentionally a full reset: the measured safe-minimum floor is
    cleared as well, so the worker can re-measure it from the default value.
    """
    data = load_status(path)
    data["waitState"] = _default_wait_state(default_wait)
    _atomic_write(path, data)
    return default_wait


def mark_arm_instance(path: Path, instance) -> None:
    """Persist a detected A1 instance so the Telegram bot can alert once."""
    data = load_status(path)
    existing = data.get("armInstance")
    instance_id = getattr(instance, "id", None)
    if isinstance(existing, dict) and existing.get("id") == instance_id:
        return
    data["armInstance"] = {
        "id": instance_id,
        "displayName": _safe_message(str(getattr(instance, "display_name", "A1 instance"))),
        "lifecycleState": str(getattr(instance, "lifecycle_state", "UNKNOWN")),
        "detectedAt": datetime.now(timezone.utc).isoformat(),
        "notifiedAt": None,
    }
    data["lastOutcome"] = "success"
    data["lastMessage"] = "OCI A1 instance detected."
    data["updatedAt"] = datetime.now(timezone.utc).isoformat()
    data["successes"] += 1
    _atomic_write(path, data)


def pending_arm_notification(path: Path) -> dict | None:
    """Return a redacted pending A1 notification, if one exists."""
    arm = load_status(path).get("armInstance")
    if not isinstance(arm, dict) or arm.get("notifiedAt") or not arm.get("id"):
        return None
    return {
        "id": arm["id"],
        "displayName": arm.get("displayName") or "A1 instance",
        "lifecycleState": arm.get("lifecycleState") or "UNKNOWN",
        "detectedAt": arm.get("detectedAt"),
    }


def mark_arm_notification_sent(path: Path, instance_id: str) -> None:
    """Mark a successful Telegram delivery for a particular A1 instance."""
    data = load_status(path)
    arm = data.get("armInstance")
    if isinstance(arm, dict) and arm.get("id") == instance_id:
        arm["notifiedAt"] = datetime.now(timezone.utc).isoformat()
        data["armInstance"] = arm
        _atomic_write(path, data)
