"""Canonical AST schema for Night Watch compiled rules.

Shared by the compiler, validator, feature fact collector, and evaluator.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Union

Operator = Literal[
    "eq",
    "neq",
    "gt",
    "gte",
    "lt",
    "lte",
    "in",
    "not_in",
    "contains_any",
    "is_missing",
]

VALID_OPERATORS: frozenset[str] = frozenset({
    "eq",
    "neq",
    "gt",
    "gte",
    "lt",
    "lte",
    "in",
    "not_in",
    "contains_any",
    "is_missing",
})

MAX_AST_DEPTH = 10


@dataclass(frozen=True)
class LeafCondition:
    fact: str
    op: Operator
    value: Any = None


@dataclass(frozen=True)
class AllCondition:
    children: tuple[ConditionNode, ...]


@dataclass(frozen=True)
class AnyCondition:
    children: tuple[ConditionNode, ...]


@dataclass(frozen=True)
class NotCondition:
    child: ConditionNode


ConditionNode = Union[LeafCondition, AllCondition, AnyCondition, NotCondition]


@dataclass(frozen=True)
class RuleOutcome:
    decision: str  # APPROVE | HOLD | DECLINE
    reason: str    # One of VALID_RULE_REASONS
    freeze: bool = False


@dataclass(frozen=True)
class CompiledRule:
    id: str
    priority: int
    enabled: bool
    text: str
    condition: ConditionNode
    outcome: RuleOutcome
    stop: bool
    referenced_facts: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CompiledRuleset:
    version: str
    default_decision: str
    default_reason: str
    rules: tuple[CompiledRule, ...]  # Sorted by (priority ascending, id code-point ascending)

    def enabled_rules(self) -> list[CompiledRule]:
        return [r for r in self.rules if r.enabled]

    def enabled_referenced_facts(self) -> list[str]:
        """Return unique referenced fact names from enabled rules in deterministic order."""
        seen: set[str] = set()
        ordered: list[str] = []
        for rule in self.rules:
            if not rule.enabled:
                continue
            for fact in rule.referenced_facts:
                if fact not in seen:
                    seen.add(fact)
                    ordered.append(fact)
        return ordered


def collect_referenced_facts(node: ConditionNode) -> tuple[str, ...]:
    """Collect all unique fact keywords referenced in a condition tree, preserving left-to-right order."""
    seen: set[str] = set()
    ordered: list[str] = []

    def _walk(n: ConditionNode) -> None:
        if isinstance(n, LeafCondition):
            if n.fact not in seen:
                seen.add(n.fact)
                ordered.append(n.fact)
        elif isinstance(n, (AllCondition, AnyCondition)):
            for child in n.children:
                _walk(child)
        elif isinstance(n, NotCondition):
            _walk(n.child)

    _walk(node)
    return tuple(ordered)


def ast_depth(node: ConditionNode) -> int:
    """Compute nesting depth of a condition tree (leaf = 1)."""
    if isinstance(node, LeafCondition):
        return 1
    if isinstance(node, NotCondition):
        return 1 + ast_depth(node.child)
    if isinstance(node, (AllCondition, AnyCondition)):
        if not node.children:
            return 1
        return 1 + max(ast_depth(c) for c in node.children)
    return 1
