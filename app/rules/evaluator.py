"""Deterministic AST evaluator for Night Watch compiled rules (§1.4).

Enforces strict JSON typing:
- bool is NEVER treated as int (isinstance(x, int) and not isinstance(x, bool)).
- No implicit coercion between str, int, and bool.
- `is_missing` ignores `value` and returns True iff the fact is missing or None.
- Missing key, None value, or type mismatch makes EVERY operator EXCEPT `is_missing`
  evaluate to False (including `neq` and `not_in`).
- In `in` and `not_in`, an element of a different type never equals the fact;
  empty list `[]` makes `in` False and `not_in` True (when the fact is present).
- `contains_any` applies Unicode NFC normalization + lowercase on both sides;
  empty string `""` matches any present string, empty list `[]` is False.
- `eq` / `neq` on strings are case-sensitive exact matches.
"""

from __future__ import annotations

import unicodedata
from typing import Any, Optional

from app.rules.ast_schema import (
    AllCondition,
    AnyCondition,
    CompiledRule,
    CompiledRuleset,
    ConditionNode,
    LeafCondition,
    NotCondition,
)
from app.rules.policy import combine_matched_outcomes
from app.state.models import RuleEvaluationResult


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_strict_bool(val: Any) -> bool:
    return isinstance(val, bool)


def _is_strict_str(val: Any) -> bool:
    return isinstance(val, str)


def _strict_type_tag(val: Any) -> Optional[str]:
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, int):
        return "int"
    if isinstance(val, str):
        return "str"
    return None


def _strict_equal(a: Any, b: Any) -> bool:
    ta = _strict_type_tag(a)
    tb = _strict_type_tag(b)
    if ta is None or ta != tb:
        return False
    return a == b


def _normalize_text(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def _eval_leaf(node: LeafCondition, facts: dict[str, Any]) -> bool:
    has_key = node.fact in facts
    raw_val = facts.get(node.fact, None)
    is_absent = (not has_key) or (raw_val is None)

    op = node.op

    if op == "is_missing":
        # Per §1.4, value is ignored: True iff fact is missing or None.
        return is_absent

    # Every operator except is_missing evaluates to False on missing or None
    if is_absent:
        return False

    if op == "eq":
        return _strict_equal(raw_val, node.value)

    if op == "neq":
        ta = _strict_type_tag(raw_val)
        tb = _strict_type_tag(node.value)
        if ta is None or ta != tb:
            return False
        return raw_val != node.value

    if op in ("gt", "gte", "lt", "lte"):
        if not (_is_strict_int(raw_val) and _is_strict_int(node.value)):
            return False
        if op == "gt":
            return raw_val > node.value
        if op == "gte":
            return raw_val >= node.value
        if op == "lt":
            return raw_val < node.value
        return raw_val <= node.value

    if op == "in":
        if not isinstance(node.value, (list, tuple)):
            return False
        ta = _strict_type_tag(raw_val)
        if ta is None:
            return False
        return any(_strict_equal(raw_val, elem) for elem in node.value)

    if op == "not_in":
        if not isinstance(node.value, (list, tuple)):
            return False
        ta = _strict_type_tag(raw_val)
        if ta is None:
            return False
        # Per §1.4: an element of a different type never equals the fact;
        # empty array [] returns True when fact is present/non-null.
        return not any(_strict_equal(raw_val, elem) for elem in node.value)

    if op == "contains_any":
        if not _is_strict_str(raw_val):
            return False
        if not isinstance(node.value, (list, tuple)):
            return False
        if not all(_is_strict_str(needle) for needle in node.value):
            return False
        haystack = _normalize_text(raw_val)
        return any(_normalize_text(needle) in haystack for needle in node.value)

    return False


def eval_condition(node: ConditionNode, facts: dict[str, Any]) -> bool:
    """Recursively evaluate a ConditionNode against computed facts."""
    if isinstance(node, LeafCondition):
        return _eval_leaf(node, facts)
    if isinstance(node, AllCondition):
        return all(eval_condition(child, facts) for child in node.children)
    if isinstance(node, AnyCondition):
        return any(eval_condition(child, facts) for child in node.children)
    if isinstance(node, NotCondition):
        return not eval_condition(node.child, facts)
    return False


def evaluate_rules(
    compiled_ruleset: Optional[CompiledRuleset],
    facts: dict[str, Any],
    default_decision: Optional[str] = None,
    default_reason: Optional[str] = None,
) -> RuleEvaluationResult:
    """Evaluate enabled rules in compiled_ruleset order against facts.

    Rules are evaluated in (priority asc, id code-point asc) order.
    If a matching rule has stop=True, evaluation halts immediately.
    If no rule matches (or compiled_ruleset is None), returns the default outcome.
    """
    eff_decision = (
        default_decision
        if default_decision is not None
        else (compiled_ruleset.default_decision if compiled_ruleset is not None else "APPROVE")
    )
    eff_reason = (
        default_reason
        if default_reason is not None
        else (compiled_ruleset.default_reason if compiled_ruleset is not None else "NONE")
    )

    if compiled_ruleset is None:
        return RuleEvaluationResult(
            decision=eff_decision,
            reason_codes=[eff_reason],
            matched_rules=[],
            should_freeze=False,
            used_default=True,
        )

    matched: list[CompiledRule] = []
    for rule in compiled_ruleset.enabled_rules():
        if eval_condition(rule.condition, facts):
            matched.append(rule)
            if rule.stop:
                break

    if not matched:
        return RuleEvaluationResult(
            decision=eff_decision,
            reason_codes=[eff_reason],
            matched_rules=[],
            should_freeze=False,
            used_default=True,
        )

    final_decision, reason_codes, should_freeze = combine_matched_outcomes(matched)
    return RuleEvaluationResult(
        decision=final_decision,
        reason_codes=reason_codes,
        matched_rules=[r.id for r in matched],
        should_freeze=should_freeze,
        used_default=False,
    )
