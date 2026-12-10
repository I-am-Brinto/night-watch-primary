"""Metadata-driven temporal feature engine and session history indexer for Night Watch.

Every f.* feature is computed strictly from its KeywordSpec metadata in
app/features/keyword_registry.py (source_event_types, grouping_key, window_minutes,
filter_name, aggregation, include_current, empty_behavior).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Optional

from app.features.builtins import compute_builtin_fact, extract_event_field
from app.features.keyword_registry import (
    KeywordSpec,
    get_keyword_spec,
    is_echoed_fact,
)
from app.rules.ast_schema import CompiledRuleset
from app.state.models import (
    CanonicalEvent,
    EventType,
    FactsResult,
    HistoryEntry,
    SessionState,
)


def record_event_in_history(
    session_state: SessionState,
    event: CanonicalEvent,
    decision: str,
    reason_codes: list[str],
) -> None:
    """Record a committed event in session history and update all acceleration indexes."""
    entry = HistoryEntry(
        event=event,
        decision=decision,
        reason_codes=list(reason_codes),
    )
    session_state.history.append(entry)
    session_state.processed_events_by_seq[event.seq] = event

    payload = event.raw_payload

    # 1. Customer index
    cust_id = event.customer_id
    if cust_id is not None:
        session_state.events_by_customer.setdefault(cust_id, []).append(entry)

    # 2. Account index (sender/owner + INTERNAL transfer receiver if in session accounts)
    account_id = event.account_id
    if account_id is not None:
        session_state.events_by_account.setdefault(account_id, []).append(entry)

    cp = payload.get("counterparty")
    cp_account_id = cp.get("account_id") if isinstance(cp, dict) else None
    if (
        event.type == EventType.TRANSFER
        and payload.get("rail") == "INTERNAL"
        and isinstance(cp_account_id, str)
        and cp_account_id in session_state.accounts
        and cp_account_id != account_id
    ):
        session_state.events_by_account.setdefault(cp_account_id, []).append(entry)

    # 3. Device index
    device_id = payload.get("device_id")
    if isinstance(device_id, str):
        session_state.events_by_device.setdefault(device_id, []).append(entry)
    if event.type == EventType.DEVICE_CHANGE:
        new_dev = payload.get("new_device_id")
        if isinstance(new_dev, str) and new_dev != device_id:
            session_state.events_by_device.setdefault(new_dev, []).append(entry)

    # 4. Card index
    card_id = payload.get("card_id")
    if isinstance(card_id, str):
        session_state.events_by_card.setdefault(card_id, []).append(entry)

    # 5. Payee index
    if isinstance(cp_account_id, str):
        session_state.events_by_payee.setdefault(cp_account_id, []).append(entry)

    # 6. Agent index
    agent_id = payload.get("agent_id")
    if isinstance(agent_id, str):
        session_state.events_by_agent.setdefault(agent_id, []).append(entry)

    # 7. Known devices by customer
    if cust_id is not None:
        if event.type == EventType.LOGIN:
            if payload.get("success") is True and isinstance(device_id, str):
                session_state.known_devices_by_customer.setdefault(cust_id, set()).add(
                    device_id
                )
        elif event.type == EventType.DEVICE_CHANGE:
            for dev_field in ("old_device_id", "new_device_id", "device_id"):
                dev_val = payload.get(dev_field)
                if isinstance(dev_val, str):
                    session_state.known_devices_by_customer.setdefault(
                        cust_id, set()
                    ).add(dev_val)
        elif event.is_money_event:
            if isinstance(device_id, str):
                session_state.known_devices_by_customer.setdefault(cust_id, set()).add(
                    device_id
                )

    # 8. Known payees and beneficiaries by customer
    if cust_id is not None:
        if (
            event.type == EventType.TRANSFER
            and decision in ("APPROVE", "HOLD")
            and isinstance(cp_account_id, str)
        ):
            session_state.known_payees_by_customer.setdefault(cust_id, set()).add(
                cp_account_id
            )
        elif event.type == EventType.BENEFICIARY_ADD:
            ben_acc = (
                cp_account_id
                if isinstance(cp_account_id, str)
                else payload.get("beneficiary_account_id")
                or payload.get("payee_account_id")
            )
            if isinstance(ben_acc, str):
                session_state.beneficiaries_by_customer.setdefault(cust_id, set()).add(
                    ben_acc
                )


def _empty_result(spec: KeywordSpec) -> Any:
    return 0 if spec.empty_behavior == "zero" else None


def _get_candidates(
    spec: KeywordSpec, event: CanonicalEvent, session_state: SessionState
) -> Optional[list[HistoryEntry]]:
    """Fetch candidate history entries using the grouping_key acceleration index.

    Returns None if the event lacks the required grouping key.
    """
    gk = spec.grouping_key
    if gk is None:
        return list(session_state.history)

    if gk == "customer":
        key = event.customer_id
        if key is None:
            return None
        return list(session_state.events_by_customer.get(key, ()))

    if gk == "account":
        key = event.account_id
        if key is None:
            return None
        return list(session_state.events_by_account.get(key, ()))

    if gk == "device":
        key = event.raw_payload.get("device_id")
        if not isinstance(key, str):
            return None
        return list(session_state.events_by_device.get(key, ()))

    if gk == "card":
        key = event.raw_payload.get("card_id")
        if not isinstance(key, str):
            return None
        return list(session_state.events_by_card.get(key, ()))

    if gk == "payee":
        cp = event.raw_payload.get("counterparty")
        key = cp.get("account_id") if isinstance(cp, dict) else None
        if not isinstance(key, str):
            return None
        return list(session_state.events_by_payee.get(key, ()))

    if gk == "agent":
        key = event.raw_payload.get("agent_id")
        if not isinstance(key, str):
            return None
        return list(session_state.events_by_agent.get(key, ()))

    return None


def _matches_filter(
    filter_name: Optional[str],
    entry: HistoryEntry,
    current_event: CanonicalEvent,
    spec: KeywordSpec,
) -> bool:
    if filter_name is None:
        # For account-grouped non-incoming features, ensure the entry's own account_id
        # matches (excluding INTERNAL transfers where this account was the receiver).
        if spec.grouping_key == "account":
            return entry.event.account_id == current_event.account_id
        return True

    if filter_name == "login_failed":
        return entry.event.raw_payload.get("success") is False

    if filter_name == "small_card_txn":
        amt = entry.event.amount
        return amt is not None and amt <= 500

    if filter_name == "incoming_credit_to_account":
        target_account = current_event.account_id
        if target_account is None:
            return False
        if entry.event.type in (EventType.SALARY_CREDIT, EventType.REMITTANCE_IN):
            return entry.event.account_id == target_account
        if entry.event.type == EventType.TRANSFER:
            cp = entry.event.raw_payload.get("counterparty")
            cp_acc = cp.get("account_id") if isinstance(cp, dict) else None
            return (
                entry.event.raw_payload.get("rail") == "INTERNAL"
                and cp_acc == target_account
                and entry.decision == "APPROVE"
            )
        return False

    return False


def compute_feature(
    spec: KeywordSpec, event: CanonicalEvent, session_state: SessionState
) -> Any:
    """Compute a single f.* temporal feature strictly from its KeywordSpec metadata."""
    candidates = _get_candidates(spec, event, session_state)
    if candidates is None:
        return _empty_result(spec)

    if spec.include_current:
        if all(e.event.seq != event.seq for e in candidates):
            candidates.append(HistoryEntry(event=event, decision="", reason_codes=[]))
    else:
        candidates = [e for e in candidates if e.event.seq != event.seq]

    allowed_types = set(spec.source_event_types) if spec.source_event_types else None
    max_delta = (
        timedelta(minutes=spec.window_minutes)
        if spec.window_minutes is not None
        else None
    )
    zero_delta = timedelta(0)

    matched: list[HistoryEntry] = []
    for entry in candidates:
        if allowed_types is not None and entry.event.type.value not in allowed_types:
            continue

        delta = event.ts - entry.event.ts
        if delta < zero_delta:
            continue
        if max_delta is not None and delta > max_delta:
            continue

        if not _matches_filter(spec.filter_name, entry, event, spec):
            continue

        matched.append(entry)

    if not matched:
        return _empty_result(spec)

    agg = spec.aggregation
    if agg == "count":
        return len(matched)

    if agg == "sum_amount":
        total = 0
        for entry in matched:
            amt = entry.event.amount
            if amt is not None:
                total += amt
        return total

    if agg == "mins_since_latest":
        latest = max(matched, key=lambda e: e.event.ts)
        delta = event.ts - latest.event.ts
        total_seconds = delta.days * 86400 + delta.seconds
        return total_seconds // 60

    if agg == "distinct_merchants":
        merchants: set[str] = set()
        for entry in matched:
            merch = entry.event.raw_payload.get("merchant")
            if isinstance(merch, dict):
                m_id = merch.get("id")
                if isinstance(m_id, str):
                    merchants.add(m_id)
        return len(merchants)

    if agg == "distinct_payees":
        payees: set[str] = set()
        for entry in matched:
            cp = entry.event.raw_payload.get("counterparty")
            if isinstance(cp, dict):
                cp_acc = cp.get("account_id")
                if isinstance(cp_acc, str):
                    payees.add(cp_acc)
        return len(payees)

    if agg == "distinct_customers":
        customers: set[str] = set()
        for entry in matched:
            c_id = entry.event.customer_id
            if c_id is not None:
                customers.add(c_id)
        return len(customers)

    return _empty_result(spec)


def build_required_facts(
    event: CanonicalEvent,
    session_state: SessionState,
    active_ruleset: Optional[CompiledRuleset],
) -> FactsResult:
    """Compute all facts referenced by enabled rules in active_ruleset.

    - all_values contains every referenced keyword (event.*, built-ins, f.* features;
      unknown keywords map to None).
    - echo_facts contains ONLY keywords where is_echoed_fact(kw) is True (built-ins and
      f.* features referenced by enabled rules; NEVER event.*, NEVER disabled rules' facts),
      preserving insertion order from active_ruleset.enabled_referenced_facts().
    """
    if active_ruleset is None:
        return FactsResult(all_values={}, echo_facts={})

    referenced = active_ruleset.enabled_referenced_facts()
    all_values: dict[str, Any] = {}
    echo_facts: dict[str, Any] = {}

    for kw in referenced:
        spec = get_keyword_spec(kw)
        if spec is None:
            val: Any = None
        elif spec.category == "event":
            val = extract_event_field(kw, event)
        elif spec.category == "builtin":
            val = compute_builtin_fact(kw, event, session_state)
        elif spec.category == "feature":
            val = compute_feature(spec, event, session_state)
        else:
            val = None

        all_values[kw] = val
        if is_echoed_fact(kw):
            echo_facts[kw] = val

    return FactsResult(all_values=all_values, echo_facts=echo_facts)
