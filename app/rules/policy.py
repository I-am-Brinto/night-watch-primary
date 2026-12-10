"""Isolated multi-rule combination policy for Night Watch.

When multiple continuing (stop=False) rules match on a single money event,
this module determines:
  1. Final decision via precedence: DECLINE > HOLD > APPROVE
  2. Combined reason_codes in evaluation order (deduplicated, preserving first-seen order;
     excluding "NONE" when any non-NONE reason exists, else ["NONE"])
  3. Whether the account should be frozen (True iff final decision is DECLINE and
     at least one matched DECLINE rule has freeze=True; per PS §10.2 step 6).
"""

from __future__ import annotations

from app.rules.ast_schema import CompiledRule

DECISION_PRECEDENCE: dict[str, int] = {
    "APPROVE": 1,
    "HOLD": 2,
    "DECLINE": 3,
}


def combine_matched_outcomes(
    matched: list[CompiledRule],
) -> tuple[str, list[str], bool]:
    """Combine outcomes of matched rules in evaluation order.

    Returns:
        (final_decision, reason_codes, should_freeze)
    """
    if not matched:
        return "APPROVE", ["NONE"], False

    # 1. Final decision by strict precedence: DECLINE > HOLD > APPROVE
    final_decision = max(
        (rule.outcome.decision for rule in matched),
        key=lambda d: DECISION_PRECEDENCE.get(d, 0),
    )

    # 2. Reason codes: preserve evaluation order, deduplicate first-seen,
    #    exclude "NONE" if any non-NONE reason exists.
    seen: set[str] = set()
    non_none_reasons: list[str] = []
    for rule in matched:
        reason = rule.outcome.reason
        if reason != "NONE" and reason not in seen:
            seen.add(reason)
            non_none_reasons.append(reason)

    reason_codes = non_none_reasons if non_none_reasons else ["NONE"]

    # 3. Freeze: True iff final decision is DECLINE and any matched DECLINE rule has freeze=True
    should_freeze = final_decision == "DECLINE" and any(
        rule.outcome.decision == "DECLINE" and rule.outcome.freeze
        for rule in matched
    )

    return final_decision, reason_codes, should_freeze
