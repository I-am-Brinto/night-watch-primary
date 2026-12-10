"""Integer-Taka banking ledger primitives for Night Watch (PS §10.1, §10.3, §10.5).

All monetary arithmetic uses strict Python ``int`` values (never floats).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.state.models import CanonicalEvent, HoldRecord, SessionState

DHAKA_TZ = timezone(timedelta(hours=6))


def _require_int_amount(amount: int) -> int:
    """Validate that an amount is a non-negative integer (rejecting bool and float)."""
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise TypeError(f"Taka amount must be an int, got {type(amount).__name__}")
    if amount < 0:
        raise ValueError(f"Taka amount must be non-negative, got {amount}")
    return amount


def dhaka_hour_key(ts: datetime) -> str:
    """Convert ``ts`` to Asia/Dhaka (UTC+06:00) and return ``YYYY-MM-DDTHH``."""
    if ts.tzinfo is None:
        dhaka_ts = ts.replace(tzinfo=DHAKA_TZ)
    else:
        dhaka_ts = ts.astimezone(DHAKA_TZ)
    return dhaka_ts.strftime("%Y-%m-%dT%H")


def credit_account(session_state: SessionState, account_id: str, amount: int) -> int:
    """Add ``amount`` Taka to ``account.available_balance`` (even if frozen).

    Returns the updated ``available_balance``.
    """
    amt = _require_int_amount(amount)
    account = session_state.accounts[account_id]
    account.available_balance += amt
    return account.available_balance


def debit_account(session_state: SessionState, account_id: str, amount: int) -> int:
    """Subtract ``amount`` Taka from ``account.available_balance``.

    Asserts ``available_balance >= amount`` and returns the updated ``available_balance``.
    """
    amt = _require_int_amount(amount)
    account = session_state.accounts[account_id]
    assert account.available_balance >= amt, (
        f"Insufficient available balance on {account_id}: "
        f"{account.available_balance} < {amt}"
    )
    account.available_balance -= amt
    return account.available_balance


def reserve_hold(session_state: SessionState, event: CanonicalEvent) -> int:
    """Reserve funds for a HOLD decision, record the ``HoldRecord``, and consume hourly capacity.

    Subtracts ``amount`` from ``available_balance``, adds ``amount`` to
    ``reserved_balance``, stores a ``HoldRecord`` under ``session_state.holds[event.seq]``,
    and increments ``session_state.hourly_hold_counts[hour_key]`` by 1.

    Returns the updated ``available_balance``.
    """
    account_id = event.account_id
    if account_id is None:
        raise ValueError(f"Event seq={event.seq} is missing account_id")

    raw_amount = event.amount
    if raw_amount is None:
        raise ValueError(f"Event seq={event.seq} is missing integer amount")
    amt = _require_int_amount(raw_amount)

    account = session_state.accounts[account_id]
    assert account.available_balance >= amt, (
        f"Insufficient available balance to hold on {account_id}: "
        f"{account.available_balance} < {amt}"
    )

    account.available_balance -= amt
    account.reserved_balance += amt

    hour_key = dhaka_hour_key(event.ts)

    rail = event.raw_payload.get("rail")
    rail_str = rail if isinstance(rail, str) else None

    counterparty = event.raw_payload.get("counterparty")
    counterparty_account_id = (
        counterparty.get("account_id")
        if isinstance(counterparty, dict)
        and isinstance(counterparty.get("account_id"), str)
        else None
    )

    customer_id = event.customer_id or account.customer_id

    session_state.holds[event.seq] = HoldRecord(
        ref_seq=event.seq,
        account_id=account_id,
        customer_id=customer_id,
        amount=amt,
        event_type=event.type,
        dhaka_hour_key=hour_key,
        rail=rail_str,
        counterparty_account_id=counterparty_account_id,
        status="OPEN",
        verdict_seq=None,
    )
    session_state.hourly_hold_counts[hour_key] = (
        session_state.hourly_hold_counts.get(hour_key, 0) + 1
    )

    return account.available_balance


def has_hold_capacity(session_state: SessionState, ts: datetime) -> bool:
    """Return True iff the Dhaka clock hour of ``ts`` has remaining hold capacity."""
    hour_key = dhaka_hour_key(ts)
    used = session_state.hourly_hold_counts.get(hour_key, 0)
    return used < session_state.config.hold_capacity_per_hour


def freeze_account(session_state: SessionState, account_id: str) -> None:
    """Permanently freeze ``account_id`` for the remainder of the night."""
    account = session_state.accounts[account_id]
    account.frozen = True
