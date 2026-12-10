"""Strict 7-step money event decision pipeline for Night Watch (PS §10.2)."""

from __future__ import annotations

from typing import Any, Callable

from app.banking.ledger import (
    credit_account,
    debit_account,
    freeze_account,
    has_hold_capacity,
    reserve_hold,
)
from app.state.models import (
    CanonicalEvent,
    EventType,
    FactsResult,
    RuleEvaluationResult,
    SessionState,
)

BuildFactsFn = Callable[[CanonicalEvent, SessionState, Any], FactsResult]
EvaluateRulesFn = Callable[[Any, dict[str, Any], str, str], RuleEvaluationResult]


def _format_fact_value(value: Any) -> str:
    """Format a fact value for human-readable explanation strings (Night 0 style)."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def format_explanation(
    decision: str,
    matched_rules: list[str],
    reason_codes: list[str],
    echo_facts: dict[str, Any],
) -> str:
    """Format a clean explanation string matching the Night 0 reference format."""
    reasons_str = ", ".join(reason_codes)
    if matched_rules:
        header = f"{decision} by {', '.join(matched_rules)} ({reasons_str})"
    else:
        header = f"{decision} by default ({reasons_str})"

    if echo_facts:
        facts_str = ", ".join(
            f"{key}={_format_fact_value(val)}" for key, val in echo_facts.items()
        )
        return f"{header}; facts: {facts_str}."
    return f"{header}."


def execute_money_pipeline(
    event: CanonicalEvent,
    session_state: SessionState,
    build_facts_fn: BuildFactsFn,
    evaluate_rules_fn: EvaluateRulesFn,
) -> dict[str, Any]:
    """Execute the exact 7-step money decision pipeline from Problem Statement §10.2.

    Order of operations:
      1. Money coming in (SALARY_CREDIT, REMITTANCE_IN): credit even if frozen -> APPROVE.
      2. Frozen account check -> DECLINE (ACCOUNT_FROZEN), no rules, no facts.
      3. Available funds check -> DECLINE (INSUFFICIENT_FUNDS), no rules, no facts.
      4. Build facts & evaluate active ruleset.
      5. Hold capacity check -> downgrade HOLD to APPROVE (HOLD_CAPACITY_EXCEEDED),
         preserving matched_rules.
      6. Freeze action -> only if final decision is DECLINE and eval_res.should_freeze.
      7. Apply money effect (APPROVE debit + INTERNAL credit; HOLD reserve; DECLINE no-op).
    """
    account_id = event.account_id
    if account_id is None:
        raise ValueError(f"Money event seq={event.seq} is missing account_id")

    amount = event.amount
    if amount is None:
        raise ValueError(f"Money event seq={event.seq} is missing integer amount")

    account = session_state.accounts[account_id]

    # Step 1: Money coming in (always credited, even into a frozen account; no rules/facts).
    if event.is_money_in:
        balance_after = credit_account(session_state, account_id, amount)
        return {
            "decision": "APPROVE",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
            "balance_after": balance_after,
            "explanation": (
                f"APPROVE {event.type.value} credit of {amount} Taka to {account_id}."
            ),
        }

    # Step 2: Frozen account (checked BEFORE available funds; no rules/facts).
    if account.frozen:
        return {
            "decision": "DECLINE",
            "reason_codes": ["ACCOUNT_FROZEN"],
            "matched_rules": [],
            "actions": [],
            "balance_after": account.available_balance,
            "explanation": (
                f"DECLINE (ACCOUNT_FROZEN): account {account_id} is frozen."
            ),
        }

    # Step 3: Available funds (no rules/facts).
    if account.available_balance < amount:
        return {
            "decision": "DECLINE",
            "reason_codes": ["INSUFFICIENT_FUNDS"],
            "matched_rules": [],
            "actions": [],
            "balance_after": account.available_balance,
            "explanation": (
                f"DECLINE (INSUFFICIENT_FUNDS): available balance "
                f"{account.available_balance} is less than {amount}."
            ),
        }

    # Step 4: Rule engine.
    facts_result = build_facts_fn(event, session_state, session_state.active_ruleset)
    eval_res = evaluate_rules_fn(
        session_state.active_ruleset,
        facts_result.all_values,
        session_state.default_decision,
        session_state.default_reason,
    )

    decision = eval_res.decision
    reason_codes = list(eval_res.reason_codes)
    matched_rules = list(eval_res.matched_rules)

    # Step 5: Hold capacity (Dhaka clock hour of event.ts).
    if decision == "HOLD" and not has_hold_capacity(session_state, event.ts):
        decision = "APPROVE"
        reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
        # matched_rules is preserved unchanged per PS §10.2 step 5.

    # Step 6: Freeze (only when final decision is DECLINE and a matched DECLINE rule froze).
    if decision == "DECLINE" and eval_res.should_freeze:
        actions: list[dict[str, str]] = [{"type": "FREEZE", "account_id": account_id}]
        freeze_account(session_state, account_id)
    else:
        actions = []

    # Step 7: Apply money effect.
    if decision == "APPROVE":
        debit_account(session_state, account_id, amount)
        if (
            event.type == EventType.TRANSFER
            and event.raw_payload.get("rail") == "INTERNAL"
        ):
            counterparty = event.raw_payload.get("counterparty")
            if isinstance(counterparty, dict):
                receiver_id = counterparty.get("account_id")
                if isinstance(receiver_id, str):
                    credit_account(session_state, receiver_id, amount)
    elif decision == "HOLD":
        reserve_hold(session_state, event)
        # INTERNAL transfer receiver is NOT credited until an analyst sends LEGIT.
    elif decision == "DECLINE":
        pass
    else:
        raise ValueError(f"Unsupported rule decision: {decision!r}")

    balance_after = account.available_balance
    explanation = format_explanation(
        decision=decision,
        matched_rules=matched_rules,
        reason_codes=reason_codes,
        echo_facts=facts_result.echo_facts,
    )

    return {
        "decision": decision,
        "reason_codes": reason_codes,
        "matched_rules": matched_rules,
        "actions": actions,
        "balance_after": balance_after,
        "facts": facts_result.echo_facts,
        "explanation": explanation,
    }
