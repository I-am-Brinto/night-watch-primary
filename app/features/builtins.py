"""Event field extraction and built-in derived fact computation for Night Watch.

Dependency rule: May import only stdlib, app.state.models, and app.features.keyword_registry.
All numeric arithmetic is pure integer math (no floating-point division or rounding).
"""

from __future__ import annotations

from datetime import timedelta, timezone
from typing import Any

from app.state.models import CanonicalEvent, SessionState

DHAKA_TZ = timezone(timedelta(hours=6))


def _is_strict_int(val: Any) -> bool:
    """True iff val is an int and not a bool."""
    return isinstance(val, int) and not isinstance(val, bool)


def extract_event_field(keyword: str, event: CanonicalEvent) -> Any:
    """Extract an event.*, customer.*, counterparty.*, or merchant.* field directly
    from CanonicalEvent.raw_payload without type coercion.

    Returns None if the field or parent object is absent or null.
    """
    payload = event.raw_payload

    if keyword.startswith("event."):
        field_name = keyword[6:]
        if field_name == "type":
            if "type" in payload:
                return payload["type"]
            return event.type.value
        return payload.get(field_name)

    if keyword.startswith("customer."):
        cust = payload.get("customer")
        if not isinstance(cust, dict):
            return None
        return cust.get(keyword[9:])

    if keyword.startswith("counterparty."):
        cp = payload.get("counterparty")
        if not isinstance(cp, dict):
            return None
        return cp.get(keyword[13:])

    if keyword.startswith("merchant."):
        merch = payload.get("merchant")
        if not isinstance(merch, dict):
            return None
        return merch.get(keyword[9:])

    return None


def _compute_counterparty_is_new(event: CanonicalEvent, session_state: SessionState) -> Any:
    cp = event.raw_payload.get("counterparty")
    if not isinstance(cp, dict):
        return None
    if cp.get("first_seen") is not None:
        return False
    cust_id = event.customer_id
    cp_account_id = cp.get("account_id")
    if cust_id is not None and isinstance(cp_account_id, str):
        known_payees = session_state.known_payees_by_customer.get(cust_id)
        if known_payees and cp_account_id in known_payees:
            return False
    return True


def _compute_counterparty_confirmed_fraud(
    event: CanonicalEvent, session_state: SessionState
) -> Any:
    cp = event.raw_payload.get("counterparty")
    if not isinstance(cp, dict):
        return None
    cp_account_id = cp.get("account_id")
    if not isinstance(cp_account_id, str):
        return None
    return cp_account_id in session_state.confirmed_fraud_payees


def _compute_device_is_new(event: CanonicalEvent, session_state: SessionState) -> Any:
    device_id = event.raw_payload.get("device_id")
    cust_id = event.customer_id
    if not isinstance(device_id, str) or cust_id is None:
        return None
    known_devices = session_state.known_devices_by_customer.get(cust_id, set())
    return device_id not in known_devices


def _compute_geo_is_home(event: CanonicalEvent, _session_state: SessionState) -> Any:
    event_geo = event.raw_payload.get("geo")
    cust = event.customer
    home_geo = cust.get("home_geo") if cust is not None else None
    if not isinstance(event_geo, str) or not isinstance(home_geo, str):
        return None
    return event_geo == home_geo


def _compute_geo_mismatch(event: CanonicalEvent, _session_state: SessionState) -> Any:
    is_home = _compute_geo_is_home(event, _session_state)
    if is_home is None:
        return None
    return not is_home


def _compute_tx_hour_dhaka(event: CanonicalEvent, _session_state: SessionState) -> int:
    return event.ts.astimezone(DHAKA_TZ).hour


def _compute_tx_is_night(event: CanonicalEvent, session_state: SessionState) -> bool:
    return session_state.config.night_start <= event.ts <= session_state.config.night_end


def _compute_account_balance(event: CanonicalEvent, session_state: SessionState) -> Any:
    account_id = event.account_id
    if account_id is None:
        return None
    account = session_state.accounts.get(account_id)
    if account is None:
        return None
    return account.available_balance


def _compute_tx_pct_of_balance(event: CanonicalEvent, session_state: SessionState) -> Any:
    amount = event.amount
    if amount is None:
        return None
    balance = _compute_account_balance(event, session_state)
    if not _is_strict_int(balance) or balance <= 0:
        return None
    return (amount * 100) // balance


def _compute_tx_multiple_of_avg_monthly_out(
    event: CanonicalEvent, _session_state: SessionState
) -> Any:
    amount = event.amount
    if amount is None:
        return None
    cust = event.customer
    avg_monthly_out = cust.get("avg_monthly_out") if cust is not None else None
    if not _is_strict_int(avg_monthly_out) or avg_monthly_out <= 0:
        return None
    return amount // avg_monthly_out


def _compute_merchant_is_foreign(event: CanonicalEvent, _session_state: SessionState) -> Any:
    merch = event.raw_payload.get("merchant")
    if not isinstance(merch, dict):
        return None
    country = merch.get("country")
    if not isinstance(country, str):
        return None
    return country != "BD"


_BUILTIN_COMPUTERS = {
    "counterparty.is_new": _compute_counterparty_is_new,
    "counterparty.confirmed_fraud": _compute_counterparty_confirmed_fraud,
    "device.is_new": _compute_device_is_new,
    "geo.is_home": _compute_geo_is_home,
    "geo.mismatch": _compute_geo_mismatch,
    "tx.hour_dhaka": _compute_tx_hour_dhaka,
    "tx.is_night": _compute_tx_is_night,
    "account.balance": _compute_account_balance,
    "tx.pct_of_balance": _compute_tx_pct_of_balance,
    "tx.multiple_of_avg_monthly_out": _compute_tx_multiple_of_avg_monthly_out,
    "merchant.is_foreign": _compute_merchant_is_foreign,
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
