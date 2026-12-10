"""Event field extraction and built-in derived fact computation for Night Watch.

Synced with official Night_Watch_Rule_Language.pdf §1.5 & §2 (p. 11).
Dependency rule: May import only stdlib, app.state.models, and app.features.keyword_registry.
All numeric arithmetic is pure integer math (no floating-point division or rounding).
"""

from __future__ import annotations

from datetime import date, timedelta, timezone
from typing import Any

from app.state.models import CanonicalEvent, EventType, SessionState

DHAKA_TZ = timezone(timedelta(hours=6))


def _is_strict_int(val: Any) -> bool:
    """True iff val is an int and not a bool."""
    return isinstance(val, int) and not isinstance(val, bool)


def extract_event_field(keyword: str, event: CanonicalEvent) -> Any:
    """Extract an event.<path> field directly from CanonicalEvent.raw_payload.

    Walks `keyword.removeprefix("event.").split(".")` on `event.raw_payload` without
    type coercion:
    - Absent key or None -> None (missing).
    - Empty string "" is present (returns "").
    - Array elements cannot be addressed (non-dict intermediate -> None).
    """
    if not keyword.startswith("event."):
        return None

    path = keyword.removeprefix("event.")
    if not path:
        return None

    parts = path.split(".")
    if parts == ["type"] and "type" not in event.raw_payload:
        return event.type.value

    curr: Any = event.raw_payload
    for part in parts:
        if not isinstance(curr, dict) or part not in curr:
            return None
        curr = curr[part]
        if curr is None:
            return None
    return curr


# ---------------------------------------------------------------------------
# 8 Official Built-In Derived Facts (§1.5 & §2 p. 11)
# ---------------------------------------------------------------------------


def _compute_account_balance(event: CanonicalEvent, session_state: SessionState) -> Any:
    if not event.is_money_out:
        return None
    account_id = event.account_id
    if account_id is None:
        return None
    account = session_state.accounts.get(account_id)
    if account is None:
        return None
    return account.available_balance


def _compute_txn_hour(event: CanonicalEvent, _session_state: SessionState) -> Any:
    if not event.is_money_out:
        return None
    return event.ts.astimezone(DHAKA_TZ).hour


def _compute_txn_geo_is_home(event: CanonicalEvent, _session_state: SessionState) -> Any:
    if event.type not in (EventType.TRANSFER, EventType.MFS_CASHOUT):
        return None
    event_geo = event.raw_payload.get("geo")
    cust = event.customer
    home_geo = cust.get("home_geo") if cust is not None else None
    if not isinstance(event_geo, str) or not isinstance(home_geo, str):
        return None
    return event_geo == home_geo


def _compute_txn_amount_pct_of_monthly_avg(
    event: CanonicalEvent, _session_state: SessionState
) -> Any:
    if not event.is_money_out:
        return None
    amount = event.amount
    if amount is None:
        return None
    cust = event.customer
    avg_monthly_out = cust.get("avg_monthly_out") if cust is not None else None
    if not _is_strict_int(avg_monthly_out):
        return None
    return (amount * 100) // max(1, avg_monthly_out)


def _compute_counterparty_is_new(
    event: CanonicalEvent, _session_state: SessionState
) -> Any:
    if event.type != EventType.TRANSFER:
        return None
    cp = event.raw_payload.get("counterparty")
    if not isinstance(cp, dict):
        return None
    return cp.get("first_seen") is None


def _compute_counterparty_first_seen_days(
    event: CanonicalEvent, _session_state: SessionState
) -> Any:
    if event.type != EventType.TRANSFER:
        return None
    cp = event.raw_payload.get("counterparty")
    if not isinstance(cp, dict):
        return None
    first_seen = cp.get("first_seen")
    if not isinstance(first_seen, str):
        return None
    try:
        first_seen_date = date.fromisoformat(first_seen)
    except ValueError:
        return None
    event_dhaka_date = event.ts.astimezone(DHAKA_TZ).date()
    return (event_dhaka_date - first_seen_date).days


def _compute_counterparty_confirmed_fraud(
    event: CanonicalEvent, session_state: SessionState
) -> Any:
    if event.type != EventType.TRANSFER:
        return None
    cp = event.raw_payload.get("counterparty")
    if not isinstance(cp, dict):
        return None
    cp_account_id = cp.get("account_id")
    if not isinstance(cp_account_id, str):
        return None
    return cp_account_id in session_state.confirmed_fraud_payees


def _compute_counterparty_mins_since_beneficiary_add(
    event: CanonicalEvent, session_state: SessionState
) -> Any:
    if event.type != EventType.TRANSFER:
        return None
    cust_id = event.customer_id
    cp = event.raw_payload.get("counterparty")
    cp_account_id = cp.get("account_id") if isinstance(cp, dict) else None
    if cust_id is None or not isinstance(cp_account_id, str):
        return None

    candidates = session_state.events_by_customer.get(cust_id, ())
    latest_entry = None
    for entry in candidates:
        if entry.event.seq == event.seq:
            continue
        if entry.event.type != EventType.BENEFICIARY_ADD:
            continue
        if entry.event.ts > event.ts:
            continue
        ben = entry.event.raw_payload.get("beneficiary")
        if not isinstance(ben, dict) or ben.get("account_id") != cp_account_id:
            continue
        if latest_entry is None or (entry.event.ts, entry.event.seq) > (
            latest_entry.event.ts,
            latest_entry.event.seq,
        ):
            latest_entry = entry

    if latest_entry is None:
        return None
    delta = event.ts - latest_entry.event.ts
    return (delta.days * 86400 + delta.seconds) // 60


_BUILTIN_COMPUTERS = {
    "account.balance": _compute_account_balance,
    "txn.hour": _compute_txn_hour,
    "txn.geo_is_home": _compute_txn_geo_is_home,
    "txn.amount_pct_of_monthly_avg": _compute_txn_amount_pct_of_monthly_avg,
    "counterparty.is_new": _compute_counterparty_is_new,
    "counterparty.first_seen_days": _compute_counterparty_first_seen_days,
    "counterparty.confirmed_fraud": _compute_counterparty_confirmed_fraud,
    "counterparty.mins_since_beneficiary_add": _compute_counterparty_mins_since_beneficiary_add,
}


def compute_builtin_fact(
    keyword: str, event: CanonicalEvent, session_state: SessionState
) -> Any:
    """Compute a registered built-in derived fact for the given event and session state.

    Returns None for unregistered keywords.
    """
    computer = _BUILTIN_COMPUTERS.get(keyword)
    if computer is None:
        return None
    return computer(event, session_state)
