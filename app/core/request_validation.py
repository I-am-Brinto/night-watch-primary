"""Strict request parsing and schema validation for Night Watch (PS §7, §8.4).

Raises ValidationError (HTTP 400) with official error codes:
- MALFORMED_JSON
- MISSING_FIELD
- INVALID_FIELD
- UNKNOWN_TYPE

Unknown extra fields on any object are ignored (PS §7.2).
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from typing import Any

from app.state.models import (
    VALID_AGE_BANDS,
    VALID_ENTRY_MODES,
    VALID_RAILS,
    VALID_SEGMENTS,
    VALID_VERDICTS,
    CanonicalEvent,
    EventType,
    ValidationError,
)

_DHAKA_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DHAKA_OFFSET = timedelta(hours=6)
_VALID_EVENT_TYPE_VALUES: frozenset[str] = frozenset(et.value for et in EventType)


def _reject_json_constant(constant: str) -> Any:
    raise ValueError(f"Non-standard JSON constant not allowed: {constant}")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_present(obj: dict[str, Any], key: str, path: str) -> Any:
    if key not in obj or obj[key] is None:
        raise ValidationError("MISSING_FIELD", f"Missing required field: {path}")
    return obj[key]


def _require_non_empty_str(obj: dict[str, Any], key: str, path: str) -> str:
    val = _require_present(obj, key, path)
    if not isinstance(val, str) or len(val) == 0:
        raise ValidationError("INVALID_FIELD", f"Field {path} must be a non-empty string")
    return val


def _require_strict_int(
    obj: dict[str, Any],
    key: str,
    path: str,
    *,
    min_value: int | None = None,
) -> int:
    val = _require_present(obj, key, path)
    if not _is_strict_int(val):
        raise ValidationError("INVALID_FIELD", f"Field {path} must be an integer")
    if min_value is not None and val < min_value:
        raise ValidationError("INVALID_FIELD", f"Field {path} must be >= {min_value}")
    return val


def _require_strict_bool(obj: dict[str, Any], key: str, path: str) -> bool:
    val = _require_present(obj, key, path)
    if not isinstance(val, bool):
        raise ValidationError("INVALID_FIELD", f"Field {path} must be a boolean")
    return val


def _require_enum_str(
    obj: dict[str, Any],
    key: str,
    path: str,
    allowed: frozenset[str],
) -> str:
    val = _require_present(obj, key, path)
    if not isinstance(val, str) or val not in allowed:
        raise ValidationError(
            "INVALID_FIELD",
            f"Field {path} must be one of {sorted(allowed)}",
        )
    return val


def _require_dict(obj: dict[str, Any], key: str, path: str) -> dict[str, Any]:
    val = _require_present(obj, key, path)
    if not isinstance(val, dict):
        raise ValidationError("INVALID_FIELD", f"Field {path} must be a JSON object")
    return val


def _validate_optional_memo(payload: dict[str, Any]) -> None:
    if "memo" not in payload or payload["memo"] is None:
        return
    if not isinstance(payload["memo"], str):
        raise ValidationError("INVALID_FIELD", "Field memo must be a string or null")


def parse_dhaka_timestamp(value: Any, field_name: str) -> datetime:
    """Parse and validate a Dhaka timestamp matching YYYY-MM-DDTHH:MM:SS+06:00."""
    if not isinstance(value, str) or not _DHAKA_TS_RE.match(value):
        raise ValidationError(
            "INVALID_FIELD",
            f"Field {field_name} must match YYYY-MM-DDTHH:MM:SS+06:00",
        )
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(
            "INVALID_FIELD",
            f"Field {field_name} is not a valid calendar timestamp",
        ) from exc
    if dt.utcoffset() != _DHAKA_OFFSET or dt.microsecond != 0:
        raise ValidationError(
            "INVALID_FIELD",
            f"Field {field_name} must use whole seconds and +06:00 offset",
        )
    return dt


def parse_iso_date(value: Any, field_name: str) -> date:
    """Parse and validate a calendar date matching YYYY-MM-DD."""
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        raise ValidationError(
            "INVALID_FIELD",
            f"Field {field_name} must match YYYY-MM-DD",
        )
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(
            "INVALID_FIELD",
            f"Field {field_name} is not a valid calendar date",
        ) from exc


def _validate_customer(payload: dict[str, Any]) -> None:
    cust = _require_dict(payload, "customer", "customer")
    _require_non_empty_str(cust, "id", "customer.id")
    _require_enum_str(cust, "segment", "customer.segment", VALID_SEGMENTS)
    _require_enum_str(cust, "age_band", "customer.age_band", VALID_AGE_BANDS)
    _require_strict_int(cust, "avg_monthly_out", "customer.avg_monthly_out", min_value=0)
    _require_non_empty_str(cust, "home_geo", "customer.home_geo")
    _require_strict_int(cust, "account_age_days", "customer.account_age_days", min_value=0)
    _require_strict_int(cust, "last_active_days", "customer.last_active_days", min_value=0)


def _validate_session_start(payload: dict[str, Any]) -> None:
    cfg = _require_dict(payload, "config", "config")
    night_start_raw = _require_present(cfg, "night_start", "config.night_start")
    night_start = parse_dhaka_timestamp(night_start_raw, "config.night_start")
    night_end_raw = _require_present(cfg, "night_end", "config.night_end")
    night_end = parse_dhaka_timestamp(night_end_raw, "config.night_end")
    if night_end < night_start:
        raise ValidationError(
            "INVALID_FIELD",
            "Field config.night_end must not be earlier than config.night_start",
        )
    _require_strict_int(cfg, "hold_capacity_per_hour", "config.hold_capacity_per_hour", min_value=0)
    _require_strict_int(cfg, "gap_timeout_ms", "config.gap_timeout_ms", min_value=0)

    accounts = _require_present(cfg, "accounts", "config.accounts")
    if not isinstance(accounts, list):
        raise ValidationError("INVALID_FIELD", "Field config.accounts must be a list")
    for idx, acct in enumerate(accounts):
        if not isinstance(acct, dict):
            raise ValidationError(
                "INVALID_FIELD",
                f"Field config.accounts[{idx}] must be a JSON object",
            )
        _require_non_empty_str(acct, "account_id", f"config.accounts[{idx}].account_id")
        _require_non_empty_str(acct, "customer_id", f"config.accounts[{idx}].customer_id")
        _require_strict_int(acct, "balance", f"config.accounts[{idx}].balance", min_value=0)

    _require_dict(cfg, "rules", "config.rules")


def _validate_rules_update(payload: dict[str, Any]) -> None:
    _require_dict(payload, "rules", "rules")


def _validate_analyst_verdict(payload: dict[str, Any]) -> None:
    _require_strict_int(payload, "ref_seq", "ref_seq", min_value=1)
    _require_enum_str(payload, "verdict", "verdict", VALID_VERDICTS)


def _validate_login(payload: dict[str, Any]) -> None:
    _validate_customer(payload)
    _require_non_empty_str(payload, "device_id", "device_id")
    _require_non_empty_str(payload, "geo", "geo")
    _require_strict_bool(payload, "success", "success")


def _validate_sim_swap(payload: dict[str, Any]) -> None:
    _validate_customer(payload)


def _validate_device_change(payload: dict[str, Any]) -> None:
    _validate_customer(payload)
    _require_non_empty_str(payload, "old_device_id", "old_device_id")
    _require_non_empty_str(payload, "new_device_id", "new_device_id")


def _validate_password_reset(payload: dict[str, Any]) -> None:
    _validate_customer(payload)
    _require_non_empty_str(payload, "device_id", "device_id")
    _require_non_empty_str(payload, "method", "method")


def _validate_beneficiary_add(payload: dict[str, Any]) -> None:
    _validate_customer(payload)
    beneficiary = _require_dict(payload, "beneficiary", "beneficiary")
    _require_non_empty_str(beneficiary, "account_id", "beneficiary.account_id")
    _require_non_empty_str(beneficiary, "bank", "beneficiary.bank")
    _require_non_empty_str(beneficiary, "name", "beneficiary.name")


def _validate_salary_credit(payload: dict[str, Any]) -> None:
    _validate_customer(payload)
    _require_non_empty_str(payload, "account_id", "account_id")
    _require_strict_int(payload, "amount", "amount", min_value=1)
    _require_non_empty_str(payload, "source", "source")


def _validate_remittance_in(payload: dict[str, Any]) -> None:
    _validate_customer(payload)
    _require_non_empty_str(payload, "account_id", "account_id")
    _require_strict_int(payload, "amount", "amount", min_value=1)
    _require_non_empty_str(payload, "source_country", "source_country")


def _validate_transfer(payload: dict[str, Any]) -> None:
    _validate_customer(payload)
    _require_non_empty_str(payload, "account_id", "account_id")
    _require_strict_int(payload, "amount", "amount", min_value=1)
    _require_enum_str(payload, "rail", "rail", VALID_RAILS)
    _require_non_empty_str(payload, "device_id", "device_id")
    _require_non_empty_str(payload, "geo", "geo")

    cp = _require_dict(payload, "counterparty", "counterparty")
    _require_non_empty_str(cp, "account_id", "counterparty.account_id")
    _require_non_empty_str(cp, "bank", "counterparty.bank")
    _require_non_empty_str(cp, "name", "counterparty.name")
    if "first_seen" not in cp:
        raise ValidationError("MISSING_FIELD", "Missing required key: counterparty.first_seen")
    if cp["first_seen"] is not None:
        parse_iso_date(cp["first_seen"], "counterparty.first_seen")

    _validate_optional_memo(payload)


def _validate_mfs_cashout(payload: dict[str, Any]) -> None:
    _validate_customer(payload)
    _require_non_empty_str(payload, "account_id", "account_id")
    _require_strict_int(payload, "amount", "amount", min_value=1)
    _require_non_empty_str(payload, "agent_id", "agent_id")
    _require_non_empty_str(payload, "geo", "geo")
    _validate_optional_memo(payload)


def _validate_card_txn(payload: dict[str, Any]) -> None:
    _validate_customer(payload)
    _require_non_empty_str(payload, "account_id", "account_id")
    _require_strict_int(payload, "amount", "amount", min_value=1)
    _require_non_empty_str(payload, "card_id", "card_id")
    merchant = _require_dict(payload, "merchant", "merchant")
    _require_non_empty_str(merchant, "id", "merchant.id")
    _require_non_empty_str(merchant, "category", "merchant.category")
    _require_non_empty_str(merchant, "country", "merchant.country")
    _require_enum_str(payload, "entry_mode", "entry_mode", VALID_ENTRY_MODES)


def _validate_bill_pay(payload: dict[str, Any]) -> None:
    _validate_customer(payload)
    _require_non_empty_str(payload, "account_id", "account_id")
    _require_strict_int(payload, "amount", "amount", min_value=1)
    _require_non_empty_str(payload, "biller_category", "biller_category")


_EVENT_VALIDATORS = {
    EventType.SESSION_START: _validate_session_start,
    EventType.SESSION_END: lambda _payload: None,
    EventType.RULES_UPDATE: _validate_rules_update,
    EventType.ANALYST_VERDICT: _validate_analyst_verdict,
    EventType.LOGIN: _validate_login,
    EventType.SIM_SWAP: _validate_sim_swap,
    EventType.DEVICE_CHANGE: _validate_device_change,
    EventType.PASSWORD_RESET: _validate_password_reset,
    EventType.BENEFICIARY_ADD: _validate_beneficiary_add,
    EventType.SALARY_CREDIT: _validate_salary_credit,
    EventType.REMITTANCE_IN: _validate_remittance_in,
    EventType.TRANSFER: _validate_transfer,
    EventType.MFS_CASHOUT: _validate_mfs_cashout,
    EventType.CARD_TXN: _validate_card_txn,
    EventType.BILL_PAY: _validate_bill_pay,
}


def validate_request_dict(payload: Any) -> CanonicalEvent:
    """Validate a parsed JSON object and return a CanonicalEvent."""
    if not isinstance(payload, dict):
        raise ValidationError("MALFORMED_JSON", "Top-level JSON payload must be an object")

    session_id = _require_non_empty_str(payload, "session_id", "session_id")
    seq = _require_strict_int(payload, "seq", "seq", min_value=1)

    ts_raw = _require_present(payload, "ts", "ts")
    ts_dt = parse_dhaka_timestamp(ts_raw, "ts")

    received_at_raw = _require_present(payload, "received_at", "received_at")
    received_at_dt = parse_dhaka_timestamp(received_at_raw, "received_at")

    raw_type = _require_present(payload, "type", "type")
    if not isinstance(raw_type, str):
        raise ValidationError("INVALID_FIELD", "Field type must be a string")
    if raw_type not in _VALID_EVENT_TYPE_VALUES:
        raise ValidationError("UNKNOWN_TYPE", f"Unknown event type: {raw_type}")
    event_type = EventType(raw_type)

    _EVENT_VALIDATORS[event_type](payload)

    canonical_payload_json = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )

    return CanonicalEvent(
        session_id=session_id,
        seq=seq,
        type=event_type,
        ts=ts_dt,
        ts_raw=ts_raw,
        received_at=received_at_dt,
        received_at_raw=received_at_raw,
        raw_payload=payload,
        canonical_payload_json=canonical_payload_json,
    )


def validate_request_bytes(raw_body: bytes) -> CanonicalEvent:
    """Decode raw HTTP body bytes as JSON, validate, and return a CanonicalEvent."""
    if not raw_body:
        raise ValidationError("MALFORMED_JSON", "Empty request body")
    try:
        text = raw_body.decode("utf-8")
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValidationError("MALFORMED_JSON", "Request body is not valid JSON") from exc

    return validate_request_dict(parsed)
