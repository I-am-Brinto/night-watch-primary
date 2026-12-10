"""Analyst verdict resolution for Night Watch (PS §10.3, §10.4)."""

from __future__ import annotations

from typing import Any

from app.banking.ledger import credit_account
from app.state.models import CanonicalEvent, EventType, SessionState

ACK_RESPONSE: dict[str, Any] = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


def process_analyst_verdict(
    event: CanonicalEvent,
    session_state: SessionState,
) -> dict[str, Any]:
    """Process an ``ANALYST_VERDICT`` event and return the standard ACK payload.

    Rules (PS §10.3–10.4):
    1. If ``verdict == "FRAUD"`` and ``ref_seq`` refers to a processed ``TRANSFER``
       event, record ``counterparty.account_id`` in ``session_state.confirmed_fraud_payees``
       regardless of what decision was originally made on that transfer.
    2. If ``ref_seq`` has an ``OPEN`` hold:
       - ``FRAUD``: release reserved funds back to ``available_balance``, mark hold
         ``RELEASED`` with ``verdict_seq = event.seq``. Never restore hourly hold capacity.
       - ``LEGIT``: capture reserved funds (subtract from ``reserved_balance``), mark
         hold ``CAPTURED`` with ``verdict_seq = event.seq``. If the held event is an
         ``INTERNAL`` ``TRANSFER``, credit the receiving ``A-`` account now.
    3. In every other case (not a HOLD, already resolved, never processed, skipped,
       future, or non-money event), perform no money mutation.
    """
    ref_seq = event.raw_payload["ref_seq"]
    verdict = event.raw_payload["verdict"]

    # 1. Confirmed fraud payee learning on any processed TRANSFER (any original decision).
    ref_event = session_state.processed_events_by_seq.get(ref_seq)
    if (
        verdict == "FRAUD"
        and ref_event is not None
        and ref_event.type == EventType.TRANSFER
    ):
        counterparty = ref_event.raw_payload.get("counterparty")
        if isinstance(counterparty, dict):
            payee_id = counterparty.get("account_id")
            if isinstance(payee_id, str):
                session_state.confirmed_fraud_payees.add(payee_id)

    # 2. Hold resolution (only if ref_seq has an OPEN hold).
    hold = session_state.holds.get(ref_seq)
    if hold is not None and hold.status == "OPEN":
        account = session_state.accounts[hold.account_id]
        assert account.reserved_balance >= hold.amount, (
            f"Reserved balance underflow on {hold.account_id}: "
            f"{account.reserved_balance} < {hold.amount}"
        )

        if verdict == "FRAUD":
            account.reserved_balance -= hold.amount
            account.available_balance += hold.amount
            hold.status = "RELEASED"
            hold.verdict_seq = event.seq
            # PS §10.3: hourly_hold_counts is NEVER decremented when a hold resolves.
        elif verdict == "LEGIT":
            account.reserved_balance -= hold.amount
            hold.status = "CAPTURED"
            hold.verdict_seq = event.seq
            if (
                hold.event_type == EventType.TRANSFER
                and hold.rail == "INTERNAL"
                and hold.counterparty_account_id
            ):
                credit_account(
                    session_state,
                    hold.counterparty_account_id,
                    hold.amount,
                )

    return {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }
