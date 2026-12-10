"""Canonical HTTP JSON response builders for Night Watch (PS §8)."""

from __future__ import annotations

from typing import Any, Optional


def build_ack_response() -> dict[str, Any]:
    """Return the exact canonical ACK response body for non-money events."""
    return {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }


def build_money_response(
    decision: str,
    reason_codes: list[str],
    matched_rules: list[str],
    actions: list[str],
    balance_after: int,
    explanation: str,
    facts: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Return a canonical money-event response containing only official contract fields.

    Omits `facts` when `facts is None` (e.g. short-circuit decisions before rule evaluation).
    """
    body: dict[str, Any] = {
        "decision": decision,
        "reason_codes": list(reason_codes),
        "matched_rules": list(matched_rules),
        "actions": list(actions),
        "balance_after": balance_after,
        "explanation": explanation,
    }
    if facts is not None:
        body["facts"] = dict(facts)
    return body


def build_error_response(code: str) -> dict[str, str]:
    """Return the exact canonical error response body."""
    return {"error": code}
