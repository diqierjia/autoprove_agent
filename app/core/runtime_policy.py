from __future__ import annotations

from typing import Any


DEFAULT_MAX_RUNTIME_SECONDS = 10 * 60
CONFIRMED_MAX_RUNTIME_SECONDS = 60 * 60
C_COMPILE_TIMEOUT_SECONDS = 60
COMPUTE_HEARTBEAT_INTERVAL_SECONDS = 15
COMPUTE_LLM_REVIEW_INTERVAL_SECONDS = 180
COMPUTE_SOFT_STOP_MIN_SECONDS = 120


def runtime_requires_confirmation(max_runtime_seconds: int) -> bool:
    return max_runtime_seconds > DEFAULT_MAX_RUNTIME_SECONDS


def has_long_runtime_confirmation(payload: dict[str, Any]) -> bool:
    if not payload.get("allow_long_runtime") and not payload.get("long_runtime_confirmed"):
        return False
    return bool(str(payload.get("long_runtime_reason") or payload.get("confirmation_reason") or "").strip())


def validate_runtime_contract(payload: dict[str, Any], *, field_prefix: str) -> tuple[bool, str]:
    try:
        max_runtime_seconds = int(payload.get("max_runtime_seconds"))
    except (TypeError, ValueError):
        return False, f"{field_prefix}.max_runtime_seconds must be an integer"
    if max_runtime_seconds <= 0:
        return False, f"{field_prefix}.max_runtime_seconds must be positive"
    if max_runtime_seconds > CONFIRMED_MAX_RUNTIME_SECONDS:
        return (
            False,
            f"{field_prefix}.max_runtime_seconds must be <= {CONFIRMED_MAX_RUNTIME_SECONDS} seconds",
        )
    if runtime_requires_confirmation(max_runtime_seconds) and not has_long_runtime_confirmation(payload):
        return (
            False,
            f"{field_prefix}.max_runtime_seconds above {DEFAULT_MAX_RUNTIME_SECONDS} seconds requires "
            "allow_long_runtime=true and long_runtime_reason",
        )
    return True, ""


def clamp_unconfirmed_runtime(payload: dict[str, Any]) -> dict[str, Any]:
    runtime = int(payload.get("max_runtime_seconds") or DEFAULT_MAX_RUNTIME_SECONDS)
    if runtime_requires_confirmation(runtime) and not has_long_runtime_confirmation(payload):
        payload = dict(payload)
        payload["max_runtime_seconds"] = DEFAULT_MAX_RUNTIME_SECONDS
    return payload
