"""Deterministic constrained-English rule compiler for Night Watch.

Compiles ruleset dicts from SESSION_START / RULES_UPDATE into canonical
CompiledRuleset ASTs (app/rules/ast_schema.py) synced with the official
Night_Watch_Rule_Language.pdf (§1.3–§1.7, §2) and the single canonical
Keyword Registry (app/features/keyword_registry.py).

Design guarantees:
- 100% deterministic, zero LLM calls, O(rule_length) parsing with LRU caching.
- Synced with all 36 event.* fields, 8 built-in facts, and 49 f.* features.
- Per §1.4 & §1.6 item 5: rules mentioning undefined concepts or unsupported
  feature windows compile to `unknown.<slug>` (evaluating as missing at runtime)
  rather than raising 422.
- Raises CompilationError (HTTP 422 COMPILATION_FAILED) on malformed ruleset
  structure, missing/ambiguous decision, reason, or stop directive, unparseable
  gibberish syntax, or AST depth exceeding MAX_AST_DEPTH.
- Preserves quoted string literals verbatim (including case and Bangla/Unicode).
- Sorts compiled rules by (priority ascending, id code-point ascending).
"""

from __future__ import annotations

from functools import lru_cache
import re
from typing import Any, Optional

from app.features.keyword_registry import KEYWORD_REGISTRY, KeywordSpec
from app.rules.ast_schema import (
    MAX_AST_DEPTH,
    AllCondition,
    AnyCondition,
    CompiledRule,
    CompiledRuleset,
    ConditionNode,
    LeafCondition,
    NotCondition,
    RuleOutcome,
    ast_depth,
    collect_referenced_facts,
)
from app.state.models import (
    CompilationError,
    VALID_RULE_DECISIONS,
    VALID_RULE_REASONS,
)

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def compile_ruleset(raw_ruleset: dict[str, Any]) -> CompiledRuleset:
    """Validate and compile a raw ruleset dictionary into a CompiledRuleset.

    Raises CompilationError on any structural or rule-text compilation error.
    """
    if not isinstance(raw_ruleset, dict):
        raise CompilationError("Ruleset must be a JSON object")

    version = raw_ruleset.get("version")
    if not isinstance(version, str) or not version.strip():
        raise CompilationError("Ruleset 'version' must be a non-empty string")

    default_obj = raw_ruleset.get("default")
    if not isinstance(default_obj, dict):
        raise CompilationError("Ruleset 'default' must be an object")

    default_decision = default_obj.get("decision")
    if not isinstance(default_decision, str) or default_decision not in VALID_RULE_DECISIONS:
        raise CompilationError(f"Invalid default decision: {default_decision!r}")

    default_reason = default_obj.get("reason")
    if not isinstance(default_reason, str) or default_reason not in VALID_RULE_REASONS:
        raise CompilationError(f"Invalid default reason: {default_reason!r}")

    raw_rules = raw_ruleset.get("rules")
    if not isinstance(raw_rules, list):
        raise CompilationError("Ruleset 'rules' must be a list")

    compiled: list[CompiledRule] = []
    seen_ids: set[str] = set()

    for idx, item in enumerate(raw_rules):
        if not isinstance(item, dict):
            raise CompilationError(f"Rule at index {idx} must be an object")

        rule_id = item.get("id")
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise CompilationError(f"Rule at index {idx} has invalid 'id'")
        if rule_id in seen_ids:
            raise CompilationError(f"Duplicate rule id: {rule_id!r}")
        seen_ids.add(rule_id)

        priority = item.get("priority")
        if not isinstance(priority, int) or isinstance(priority, bool):
            raise CompilationError(f"Rule {rule_id!r} 'priority' must be an integer")

        enabled = item.get("enabled")
        if not isinstance(enabled, bool):
            raise CompilationError(f"Rule {rule_id!r} 'enabled' must be a boolean")

        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise CompilationError(f"Rule {rule_id!r} 'text' must be a non-empty string")

        condition, outcome, stop, referenced_facts = _compile_rule_text_cached(text)

        compiled.append(
            CompiledRule(
                id=rule_id,
                priority=priority,
                enabled=enabled,
                text=text,
                condition=condition,
                outcome=outcome,
                stop=stop,
                referenced_facts=referenced_facts,
            )
        )

    # Sort deterministically by (priority ascending, id code-point ascending)
    compiled.sort(key=lambda r: (r.priority, r.id))

    return CompiledRuleset(
        version=version,
        default_decision=default_decision,
        default_reason=default_reason,
        rules=tuple(compiled),
    )


def clear_compiler_cache() -> None:
    """Clear the single-rule compilation LRU cache (useful in tests)."""
    _compile_rule_text_cached.cache_clear()


@lru_cache(maxsize=2048)
def _compile_rule_text_cached(
    text: str,
) -> tuple[ConditionNode, RuleOutcome, bool, tuple[str, ...]]:
    """Compile a single rule text into (condition, outcome, stop, referenced_facts)."""
    return _compile_rule_text(text)


# ---------------------------------------------------------------------------
# Stage 1: String literal masking (preserves case, commas, Bangla/Unicode)
# ---------------------------------------------------------------------------

_DOUBLE_QUOTE_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
# Single-quoted literal only when not preceded/followed by a word char (avoids customer's, don't, it's)
_SINGLE_QUOTE_RE = re.compile(r"(?<!\w)'([^']*)'(?!\w)")
_STR_TOKEN_RE = re.compile(r"__STR_(\d+)__")


def _mask_quoted_strings(text: str) -> tuple[str, list[str]]:
    strings: list[str] = []

    def _repl_double(m: re.Match[str]) -> str:
        raw = m.group(1).replace('\\"', '"').replace("\\\\", "\\")
        idx = len(strings)
        strings.append(raw)
        return f"__STR_{idx}__"

    def _repl_single(m: re.Match[str]) -> str:
        idx = len(strings)
        strings.append(m.group(1))
        return f"__STR_{idx}__"

    masked = _DOUBLE_QUOTE_RE.sub(_repl_double, text)
    masked = _SINGLE_QUOTE_RE.sub(_repl_single, masked)
    return masked, strings


def _unmask_string_token(token: str, strings: list[str]) -> Optional[str]:
    m = re.fullmatch(r"__STR_(\d+)__", token.strip())
    if m:
        return strings[int(m.group(1))]
    return None


def _make_unknown_slug(text: str) -> str:
    """Turn an undefined concept description into a deterministic unknown.<slug> fact name."""
    cleaned = re.sub(r"^(?:the|a|an|this|that|whether)\s+", "", text.strip(), flags=re.I)
    slug = re.sub(r"[^a-z0-9]+", "_", cleaned.lower()).strip("_")
    if not slug:
        slug = "concept"
    return f"unknown.{slug[:64]}"


# ---------------------------------------------------------------------------
# Stage 2: Stop directive, outcome vs condition splitting, and outcome parsing
# ---------------------------------------------------------------------------

_STOP_TRUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bdon'?t\s+check\s+(?:any\s+)?(?:further|more|other|the\s+rest\s+of\s+the)\s+rules?\b", re.I),
    re.compile(r"\bdo\s+not\s+check\s+(?:any\s+)?(?:further|more|other|the\s+rest\s+of\s+the)\s+rules?\b", re.I),
    re.compile(r"\bstop\s+checking(?:\s+(?:any\s+)?(?:further|more|other|the\s+rest|remaining)\s+rules?)?\b", re.I),
    re.compile(r"\bstop(?:\s+right)?\s+here\b", re.I),
    re.compile(r"\bstop\s+evaluating(?:\s+(?:any\s+)?(?:further|more|other)\s+rules?)?\b", re.I),
    re.compile(r"\bdon'?t\s+evaluate\s+(?:any\s+)?(?:further|more|other)\s+rules?\b", re.I),
    re.compile(r"\bdo\s+not\s+evaluate\s+(?:any\s+)?(?:further|more|other)\s+rules?\b", re.I),
    re.compile(r"\bno\s+further\s+rules?(?:\s+(?:should|will)\s+be\s+checked)?\b", re.I),
    re.compile(r"\bshort[- ]?circuit\b", re.I),
    re.compile(r"\bstop\s*=\s*true\b", re.I),
)

_STOP_FALSE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bkeep\s+checking(?:\s+(?:the\s+)?(?:rest|remaining|other|further|more)(?:\s+rules?)?)?\b", re.I),
    re.compile(r"\bcontinue\s+checking(?:\s+(?:the\s+)?(?:rest|remaining|other|further|more)(?:\s+rules?)?)?\b", re.I),
    re.compile(r"\bcheck\s+the\s+(?:rest|remaining|other)(?:\s+rules?)?\b", re.I),
    re.compile(r"\bkeep\s+evaluating(?:\s+(?:the\s+)?(?:rest|remaining|other)(?:\s+rules?)?)?\b", re.I),
    re.compile(r"\bcontinue\s+evaluating(?:\s+(?:the\s+)?(?:rest|remaining|other)(?:\s+rules?)?)?\b", re.I),
    re.compile(r"\bdon'?t\s+stop(?:\s+here)?\b", re.I),
    re.compile(r"\bdo\s+not\s+stop(?:\s+here)?\b", re.I),
    re.compile(r"\bstop\s*=\s*false\b", re.I),
)


def _extract_stop_flag(text: str) -> tuple[Optional[bool], str]:
    """Detect stop=True / stop=False directive and return (stop_flag, cleaned_text)."""
    has_true = any(p.search(text) for p in _STOP_TRUE_PATTERNS)
    has_false = any(p.search(text) for p in _STOP_FALSE_PATTERNS)

    if has_true and has_false:
        raise CompilationError("Conflicting stop/continue directives in rule")
    if not has_true and not has_false:
        return None, text

    stop_val = has_true
    cleaned = text
    parts = re.split(r"\.\s+", cleaned)
    if len(parts) > 1:
        kept_parts: list[str] = []
        for part in parts:
            if any(p.search(part) for p in _STOP_TRUE_PATTERNS + _STOP_FALSE_PATTERNS):
                continue
            kept_parts.append(part)
        if kept_parts:
            cleaned = ". ".join(kept_parts)

    for p in _STOP_TRUE_PATTERNS + _STOP_FALSE_PATTERNS:
        cleaned = re.sub(
            r"(?:[,;]\s*(?:and\s+)?|\band\s+)?(?:once\s+that\s+matches,\s*)?" + p.pattern,
            "",
            cleaned,
            flags=re.I,
        )

    cleaned = cleaned.strip().rstrip(".,;").strip()
    return stop_val, cleaned


def _find_top_level_keyword(text: str, pattern: re.Pattern[str]) -> Optional[re.Match[str]]:
    """Find the first regex match occurring at paren/bracket depth 0."""
    for m in pattern.finditer(text):
        depth = 0
        for ch in text[: m.start()]:
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth = max(0, depth - 1)
        if depth == 0:
            return m
    return None


_OUTCOME_START_RE = re.compile(
    r",\s*(?=(?:decline|declined|reject|block|hold|flag|review|escalate|approve|allow|permit)\b)",
    re.I,
)


def _split_condition_and_outcome(text: str) -> tuple[str, str]:
    """Split a rule (with stop directive already removed) into (condition_text, outcome_text)."""
    s = text.strip().rstrip(".").strip()
    if not s:
        raise CompilationError("Empty rule text")

    # Structure A: Condition-first ("If <cond>, [then] <outcome>" or "When <cond>, [then] <outcome>")
    m_lead = re.match(r"^(?:if|when)\s+", s, re.I)
    if m_lead:
        rest = s[m_lead.end() :].strip()
        m_then = _find_top_level_keyword(rest, re.compile(r"(?:,\s*|\s+)then\s+", re.I))
        if m_then:
            cond_part = rest[: m_then.start()].strip().rstrip(",").strip()
            out_part = rest[m_then.end() :].strip()
            return cond_part, out_part

        matches = []
        for m in _OUTCOME_START_RE.finditer(rest):
            depth = 0
            for ch in rest[: m.start()]:
                if ch in "([":
                    depth += 1
                elif ch in ")]":
                    depth = max(0, depth - 1)
            if depth == 0:
                matches.append(m)
        if matches:
            m_out = matches[-1]
            cond_part = rest[: m_out.start()].strip()
            out_part = rest[m_out.end() :].strip()
            return cond_part, out_part

        raise CompilationError(f"Could not separate condition and outcome in rule: {text!r}")

    # Structure B: Outcome-first ("<outcome> when/if <cond>")
    m_when_if = _find_top_level_keyword(s, re.compile(r"\s+(?:when|if)\s+", re.I))
    if m_when_if:
        out_part = s[: m_when_if.start()].strip().rstrip(",").strip()
        cond_part = s[m_when_if.end() :].strip()
        return cond_part, out_part

    raise CompilationError(f"Rule must follow 'If/When <cond>, <outcome>' or '<outcome> when/if <cond>': {text!r}")


_DECISION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("DECLINE", re.compile(r"\b(?:decline|declined|reject|block)\b", re.I)),
    ("HOLD", re.compile(r"\b(?:hold|held|flag|review|escalate|queue)\b", re.I)),
    ("APPROVE", re.compile(r"\b(?:approve|approved|allow|permit)\b", re.I)),
)

_REASON_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ACCOUNT_TAKEOVER", re.compile(r"\b(?:ACCOUNT_TAKEOVER|account\s+takeover|ato|takeover)\b", re.I)),
    ("MULE_ACTIVITY", re.compile(r"\b(?:MULE_ACTIVITY|mule\s+activity|money\s+mule|mule\s+account|mule)\b", re.I)),
    ("SOCIAL_ENGINEERING_SCAM", re.compile(r"\b(?:SOCIAL_ENGINEERING_SCAM|social\s+engineering\s+scam|social\s+engineering|scam)\b", re.I)),
    ("CARD_TESTING", re.compile(r"\b(?:CARD_TESTING|card\s+testing|card[- ]?test(?:ing)?|card\s+probing)\b", re.I)),
    ("DORMANT_REACTIVATION", re.compile(r"\b(?:DORMANT_REACTIVATION|dormant\s+reactivation|dormant\s+account(?:\s+reactivation)?|reactivation)\b", re.I)),
    ("NONE", re.compile(r"\b(?:reason\s+none|as\s+none|no\s+reason|without\s+a?\s*reason|NONE)\b", re.I)),
)

_FREEZE_POS_RE = re.compile(
    r"\b(?:freeze\s+(?:the\s+|this\s+)?account|freeze\s+it|account\s+freeze|freeze\s*=\s*true)\b",
    re.I,
)
_FREEZE_NEG_RE = re.compile(r"\b(?:don'?t|do\s+not|never)\s+freeze\b", re.I)


def _parse_outcome(outcome_text: str) -> RuleOutcome:
    if not outcome_text.strip():
        raise CompilationError("Empty outcome clause")

    found_decisions = [dec for dec, pat in _DECISION_PATTERNS if pat.search(outcome_text)]
    if len(found_decisions) != 1:
        raise CompilationError(f"Could not determine unique decision from outcome: {outcome_text!r}")
    decision = found_decisions[0]

    found_reasons = [reason for reason, pat in _REASON_PATTERNS if pat.search(outcome_text)]
    specific_reasons = [r for r in found_reasons if r != "NONE"]
    if len(specific_reasons) > 1:
        raise CompilationError(f"Ambiguous reasons {specific_reasons} in outcome: {outcome_text!r}")
    if len(specific_reasons) == 1:
        reason = specific_reasons[0]
    elif "NONE" in found_reasons:
        reason = "NONE"
    elif decision == "APPROVE" and not re.search(r"\b(?:as|reason|for)\s+\w+", outcome_text, re.I):
        reason = "NONE"
    else:
        raise CompilationError(f"Missing or unrecognized reason code in outcome: {outcome_text!r}")

    freeze = bool(_FREEZE_POS_RE.search(outcome_text)) and not bool(_FREEZE_NEG_RE.search(outcome_text))
    return RuleOutcome(decision=decision, reason=reason, freeze=freeze)


# ---------------------------------------------------------------------------
# Stage 3: Condition AST parser (ALL / ANY / NOT + atomic predicates)
# ---------------------------------------------------------------------------

_EXPLANATORY_PARENS_RE = re.compile(
    r"\(\s*(?:a\s+)?transfers?\s*,\s*MFS\s+cash-?outs?\s*,\s*card\s+payments?\s+or\s+bill\s+payments?\s*\)",
    re.I,
)

_FILLER_PREFIX_RE = re.compile(
    r"^(?:on\s+top\s+of\s+(?:both\s+of\s+those|all\s+of\s+those|that)|in\s+addition|additionally|furthermore|also|at\s+the\s+same\s+time)(?:,?\s+)",
    re.I,
)

_ALL_HEADER_RE = re.compile(
    r"^(?:all\s+of\s+the\s+following(?:\s+(?:are\s+true|hold|apply))?|all\s+of\s+these|both\s+of\s+the\s+following|(?:both|two|three|four|five|six|\d+)\s+things\s+come\s+together)\s*:\s*",
    re.I,
)

_ANY_HEADER_RE = re.compile(
    r"^(?:any\s+of\s+the\s+following(?:\s+(?:is\s+true|are\s+true|hold|apply))?|any\s+of\s+these|at\s+least\s+one\s+of\s+the\s+following|one\s+of\s+the\s+following)\s*:\s*",
    re.I,
)

_EMPTY_ALL_RE = re.compile(
    r"^all\s+of\s+an\s+empty\s+list\s+of\s+conditions(?:\s+(?:are|is)\s+met)?(?:\s*,\s*which\s+is\s+always\s+true)?$",
    re.I,
)

_EMPTY_ANY_RE = re.compile(
    r"^any\s+of\s+an\s+empty\s+list\s+of\s+conditions(?:\s+(?:are|is)\s+met)?(?:\s*,\s*which\s+is\s+never\s+true)?$",
    re.I,
)

# Phrases where "or" is part of a comparator, predicate, or compound noun phrase, NOT a boolean combinator
_COMPARATOR_OR_FOLLOW_RE = re.compile(
    r"^(?:more|less|fewer|greater|higher|lower|above|below|equal|older|younger|null|missing|mfs\s+cash-?outs?|cash-?outs?)\b",
    re.I,
)

_NOUN_OR_BEFORE_RE = re.compile(
    r"\b(?:transfers?|log\s*ins?|mfs\s+cash-?outs?|cash-?outs?|card\s+(?:payments?|transactions?|txns?)|bill\s+payments?|outgoing\s+payments?|missing|null)\s*$",
    re.I,
)

_NOUN_OR_AFTER_RE = re.compile(
    r"^(?:transfers?|log\s*ins?|mfs\s+cash-?outs?|cash-?outs?|card\s+(?:payments?|transactions?|txns?)|bill\s+payments?|outgoing\s+payments?|missing|null)\b",
    re.I,
)

_LIST_ITEM_START_RE = re.compile(
    r"^(?:__STR_\d+__|the\s+number\s+-?[\d,]+|the\s+string\s+__STR_\d+__|the\s+boolean\s+(?:true|false)\b|-?\d+\b|true\b|false\b)",
    re.I,
)

_LIST_INTRO_RE = re.compile(
    r"\b(?:contains|includes|mentions|in|one\s+of|none\s+of)\b",
    re.I,
)


def _strip_outer_parens(s: str) -> str:
    s = s.strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        wraps_all = True
        for i, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(s) - 1:
                    wraps_all = False
                    break
        if wraps_all and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _strip_fillers(s: str) -> str:
    prev = None
    cur = s.strip()
    while cur != prev:
        prev = cur
        cur = _FILLER_PREFIX_RE.sub("", cur).strip()
    return cur


def _split_top_level_bool(s: str, op: str) -> list[str]:
    """Split condition text on top-level boolean 'and' or 'or'."""
    if op == "and":
        sep_re = re.compile(r"(?:,\s+and\s+|\s+and\s+)", re.I)
    else:
        sep_re = re.compile(r"(?:,\s+or\s+|\s+or\s+)", re.I)

    parts: list[str] = []
    last_idx = 0
    paren_depth = 0
    bracket_depth = 0
    either_depth = 0

    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "(":
            paren_depth += 1
            i += 1
            continue
        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            i += 1
            continue
        if ch == "[":
            bracket_depth += 1
            i += 1
            continue
        if ch == "]":
            bracket_depth = max(0, bracket_depth - 1)
            i += 1
            continue

        if paren_depth == 0 and bracket_depth == 0:
            m_either = re.match(r"\beither\b", s[i:], re.I)
            if m_either and (i == 0 or not s[i - 1].isalnum()):
                either_depth += 1
                i += m_either.end()
                continue

            m_sep = sep_re.match(s, i)
            if m_sep:
                after = s[m_sep.end() :].lstrip()
                before_chunk = s[last_idx : m_sep.start()]
                if op == "or":
                    if _COMPARATOR_OR_FOLLOW_RE.match(after):
                        i = m_sep.end()
                        continue
                    if _NOUN_OR_BEFORE_RE.search(before_chunk) and _NOUN_OR_AFTER_RE.match(after):
                        i = m_sep.end()
                        continue
                    if either_depth > 0:
                        either_depth = max(0, either_depth - 1)
                        i = m_sep.end()
                        continue
                    if _LIST_ITEM_START_RE.match(after) and _LIST_INTRO_RE.search(before_chunk):
                        i = m_sep.end()
                        continue

                if op == "and":
                    if m_sep.group(0).lstrip().startswith(","):
                        either_depth = 0
                    # Do not split ", and " inside a value list
                    if _LIST_ITEM_START_RE.match(after) and _LIST_INTRO_RE.search(before_chunk):
                        i = m_sep.end()
                        continue

                parts.append(s[last_idx : m_sep.start()].strip())
                last_idx = m_sep.end()
                i = m_sep.end()
                continue

        i += 1

    parts.append(s[last_idx:].strip())
    return [p for p in parts if p]


def _split_header_list(s: str, kind: str) -> list[str]:
    """Split a comma/conjunction-separated list after an ALL/ANY header."""
    conj = "and" if kind == "all" else "or"
    sep_re = re.compile(rf"(?:,\s+{conj}\s+|,\s+)", re.I)

    parts: list[str] = []
    last_idx = 0
    paren_depth = 0
    bracket_depth = 0
    i = 0
    n = len(s)

    while i < n:
        ch = s[i]
        if ch == "(":
            paren_depth += 1
            i += 1
            continue
        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            i += 1
            continue
        if ch == "[":
            bracket_depth += 1
            i += 1
            continue
        if ch == "]":
            bracket_depth = max(0, bracket_depth - 1)
            i += 1
            continue

        if paren_depth == 0 and bracket_depth == 0:
            m_sep = sep_re.match(s, i)
            if m_sep:
                after = s[m_sep.end() :].lstrip()
                before = s[last_idx : m_sep.start()]
                # Do not split commas inside value lists or explanatory clauses
                if re.match(r"^(?:ignoring\s+case\b|which\s+is\s+(?:always|never)\s+true\b)", after, re.I):
                    i = m_sep.end()
                    continue
                if _LIST_ITEM_START_RE.match(after) and _LIST_INTRO_RE.search(before):
                    i = m_sep.end()
                    continue
                parts.append(s[last_idx : m_sep.start()].strip())
                last_idx = m_sep.end()
                i = m_sep.end()
                continue
        i += 1

    parts.append(s[last_idx:].strip())
    return [p for p in parts if p]


def _flatten_all(nodes: list[ConditionNode]) -> ConditionNode:
    flat: list[ConditionNode] = []
    for n in nodes:
        if isinstance(n, AllCondition):
            flat.extend(n.children)
        else:
            flat.append(n)
    if len(flat) == 1:
        return flat[0]
    return AllCondition(tuple(flat))


def _flatten_any(nodes: list[ConditionNode]) -> ConditionNode:
    flat: list[ConditionNode] = []
    for n in nodes:
        if isinstance(n, AnyCondition):
            flat.extend(n.children)
        else:
            flat.append(n)
    if len(flat) == 1:
        return flat[0]
    return AnyCondition(tuple(flat))


def _parse_condition(text: str, strings: list[str]) -> ConditionNode:
    s = _strip_outer_parens(_strip_fillers(text))
    if not s:
        raise CompilationError("Empty condition expression")

    # 0. Spoken empty groups (§1.7)
    if _EMPTY_ALL_RE.match(s):
        return AllCondition(())
    if _EMPTY_ANY_RE.match(s):
        return AnyCondition(())

    # 1. Explicit ALL header ("three things come together: ...", "all of the following: ...")
    m_all_hdr = _ALL_HEADER_RE.match(s)
    if m_all_hdr:
        body = s[m_all_hdr.end() :].strip()
        items = _split_header_list(body, "all")
        if not items:
            return AllCondition(())
        return _flatten_all([_parse_condition(item, strings) for item in items])

    # 2. Explicit ANY header ("any of the following: ...", "at least one of the following: ...")
    m_any_hdr = _ANY_HEADER_RE.match(s)
    if m_any_hdr:
        body = s[m_any_hdr.end() :].strip()
        items = _split_header_list(body, "any")
        if not items:
            return AnyCondition(())
        return _flatten_any([_parse_condition(item, strings) for item in items])

    # 3. "neither <A> nor <B>"
    m_neither = re.match(r"^neither\s+(.+?)\s+nor\s+(.+)$", s, re.I)
    if m_neither:
        left = _parse_condition(m_neither.group(1), strings)
        right = _parse_condition(m_neither.group(2), strings)
        return AllCondition((NotCondition(left), NotCondition(right)))

    # 4. Top-level OR (outside parens/brackets and outside 'either ... or ...')
    or_parts = _split_top_level_bool(s, "or")
    if len(or_parts) > 1:
        return _flatten_any([_parse_condition(p, strings) for p in or_parts])

    # 5. Top-level AND (outside parens/brackets)
    and_parts = _split_top_level_bool(s, "and")
    if len(and_parts) > 1:
        return _flatten_all([_parse_condition(p, strings) for p in and_parts])

    # 6. Explicit "either <A> or <B> [or <C>...]"
    if re.match(r"^either\s+", s, re.I):
        inner = re.sub(r"^either\s+", "", s, count=1, flags=re.I).strip()
        either_or_parts = _split_top_level_bool(inner, "or")
        if len(either_or_parts) > 1:
            return _flatten_any([_parse_condition(p, strings) for p in either_or_parts])
        raise CompilationError(f"'either' without matching 'or' in: {text!r}")

    # 7. Explicit NOT prefix ("not (...)", "it is not the case that ...", "not <cond>")
    m_not = re.match(
        r"^(?:it\s+is\s+not\s+the\s+case\s+that|it'?s\s+not\s+the\s+case\s+that|not)\s+(.+)$",
        s,
        re.I,
    )
    if m_not:
        return NotCondition(_parse_condition(m_not.group(1), strings))

    # 8. Atomic predicate (direct keyword syntax, constrained-English, or unknown concept)
    return _parse_atomic_predicate(s, strings)


# ---------------------------------------------------------------------------
# Stage 4: Typed literal, list, and numeric comparison helpers (§1.7)
# ---------------------------------------------------------------------------

_EMPTY_VALUE_LIST_RE = re.compile(
    r"^(?:an?\s+)?empty\s+list(?:\s+of\s+values)?(?:\s*,\s*which\s+is\s+(?:never|always)\s+true(?:\s+when\s+present)?)?$",
    re.I,
)


def _parse_int_literal(raw: str) -> int:
    cleaned = raw.strip().replace(",", "")
    if not re.fullmatch(r"-?\d+", cleaned):
        raise CompilationError(f"Expected integer literal, got: {raw!r}")
    return int(cleaned)


def _parse_explicit_literal(raw: str, strings: list[str]) -> tuple[bool, Any]:
    """Parse an explicitly typed or quoted literal (supports §1.7 intentional type mismatches).

    Returns (matched, value).
    """
    tok = raw.strip()

    # "the number 1"
    m_num = re.fullmatch(r"the\s+number\s+(-?[\d,]+)", tok, re.I)
    if m_num:
        return True, _parse_int_literal(m_num.group(1))

    # "the string \"7000\""
    m_str = re.fullmatch(r"the\s+string\s+(__STR_\d+__)", tok, re.I)
    if m_str:
        return True, _unmask_string_token(m_str.group(1), strings)

    # "the boolean true" / "the boolean false"
    m_bool = re.fullmatch(r"the\s+boolean\s+(true|false)", tok, re.I)
    if m_bool:
        return True, (m_bool.group(1).lower() == "true")

    # Directly quoted string token
    unmasked = _unmask_string_token(tok, strings)
    if unmasked is not None:
        return True, unmasked

    return False, None


def _parse_typed_literal(
    raw: str,
    value_type: Optional[str],
    strings: list[str],
    *,
    strict_unknown: bool = False,
) -> Any:
    tok = raw.strip()
    matched, val = _parse_explicit_literal(tok, strings)
    if matched:
        return val

    if value_type == "int":
        return _parse_int_literal(tok)
    if value_type == "bool":
        low = tok.lower()
        if low == "true":
            return True
        if low == "false":
            return False
        if re.fullmatch(r"-?[\d,]+", tok):
            return _parse_int_literal(tok)
        raise CompilationError(f"Expected boolean literal, got: {raw!r}")
    if value_type == "str":
        if tok.lower() == "true":
            return True
        if tok.lower() == "false":
            return False
        return tok

    # Unknown fact type (value_type is None): infer JSON primitive
    low = tok.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"-?[\d,]+", tok):
        return _parse_int_literal(tok)
    if strict_unknown:
        raise CompilationError(f"Expected typed literal, got: {raw!r}")
    return tok


def _parse_value_list(
    raw: str,
    value_type: Optional[str],
    strings: list[str],
    *,
    strict_unknown: bool = False,
) -> list[Any]:
    s = raw.strip()
    # Strip spoken intro wrappers like "these:", "the following:", ", ignoring case:"
    s = re.sub(r"^(?:,?\s*ignoring\s+case\s*:?\s*)", "", s, flags=re.I).strip()
    s = re.sub(r"^(?:these|the\s+following)\s*:\s*", "", s, flags=re.I).strip()
    s = re.sub(r"^(?:,?\s*ignoring\s+case\s*:?\s*)", "", s, flags=re.I).strip()

    if _EMPTY_VALUE_LIST_RE.match(s):
        return []
    if (s.startswith("[") and s.endswith("]")) or (s.startswith("(") and s.endswith(")")):
        s = s[1:-1].strip()
    if not s:
        return []

    items = re.split(r"\s*,\s*(?:or|and)\s+|\s+or\s+|\s*,\s*", s, flags=re.I)
    result: list[Any] = []
    for item in items:
        item = item.strip()
        if not item:
            continue
        result.append(
            _parse_typed_literal(item, value_type, strings, strict_unknown=strict_unknown)
        )
    return result


def _parse_numeric_comparison(fragment: str) -> Optional[tuple[str, int]]:
    """Parse an English or symbolic numeric comparison fragment into (op, int_value)."""
    s = fragment.strip()
    sym_patterns: tuple[tuple[str, str], ...] = (
        ("gte", r">=\s*(-?[\d,]+)"),
        ("lte", r"<=\s*(-?[\d,]+)"),
        ("neq", r"!=\s*(-?[\d,]+)"),
        ("eq", r"==?\s*(-?[\d,]+)"),
        ("gt", r">\s*(-?[\d,]+)"),
        ("lt", r"<\s*(-?[\d,]+)"),
    )
    for op, pat in sym_patterns:
        m = re.search(pat, s)
        if m:
            return op, _parse_int_literal(m.group(1))

    unit = (
        r"(?:\s*(?:Taka|BDT|minutes?|mins?|days?|times?|hours?|%|percent|x|"
        r"outgoing\s+payments?|payments?|transactions?|credits?|cash-?outs?|"
        r"bill\s+payments?|bills?|merchants?|payees?|senders?|payers?|"
        r"accounts?|customers?|people|devices?|agents?|transfers?|logins?))?"
    )
    eng_patterns: tuple[tuple[str, str], ...] = (
        ("lte", rf"(-?[\d,]+){unit}\s+ago\s+or\s+less\b"),
        ("gte", rf"(-?[\d,]+){unit}\s+ago\s+or\s+more\b"),
        ("gte", rf"(-?[\d,]+){unit}\s+or\s+(?:more|greater|higher|above)\b"),
        ("lte", rf"(-?[\d,]+){unit}\s+or\s+(?:less|fewer|lower|below)\b"),
        ("gte", rf"\b(?:at\s+least|no\s+less\s+than|not\s+less\s+than)\s+(-?[\d,]+)\b"),
        ("lte", rf"\b(?:at\s+most|no\s+more\s+than|not\s+more\s+than|within(?:\s+the\s+last)?|in\s+the\s+last)\s+(-?[\d,]+)\b"),
        ("gt", rf"\b(?:more\s+than|greater\s+than|over|above|exceeds?|exceeding|higher\s+than|older\s+than)\s+(-?[\d,]+)\b"),
        ("lt", rf"\b(?:less\s+than|fewer\s+than|under|below|lower\s+than|younger\s+than)\s+(-?[\d,]+)\b"),
        ("neq", rf"\b(?:is\s+not\s+equal\s+to|not\s+equal\s+to|is\s+something\s+other\s+than|does\s+not\s+equal|is\s+not)\s+(-?[\d,]+)\b"),
        ("eq", rf"\b(?:exactly|equal\s+to|equals|is)\s+(?:the\s+number\s+)?(-?[\d,]+)\b"),
    )
    for op, pat in eng_patterns:
        m = re.search(pat, s, re.I)
        if m:
            return op, _parse_int_literal(m.group(1))

    return None


def _parse_predicate_rhs(
    kw: str,
    rest: str,
    value_type: Optional[str],
    strings: list[str],
    *,
    strict_unknown: bool = False,
) -> Optional[ConditionNode]:
    """Parse an operator + value RHS for any keyword (known or unknown)."""
    r = rest.strip()
    if not r:
        return None

    # 1. is_missing / is_present (§1.4: is_missing ignores value)
    if re.fullmatch(
        r"(?:is\s+missing(?:\s+or\s+null)?|is\s+null(?:\s+or\s+missing)?|is\s+not\s+present|is_missing(?:\s+(?:true|false|null))?)",
        r,
        re.I,
    ):
        return LeafCondition(kw, "is_missing", None)
    if re.fullmatch(
        r"(?:is\s+not\s+missing(?:\s+or\s+null)?|is\s+present|is\s+not\s+null)",
        r,
        re.I,
    ):
        return NotCondition(LeafCondition(kw, "is_missing", None))

    # 2. contains_any
    m_ca = re.match(
        r"^(?:contains_any|contains\s+any\s+of(?:\s+these)?(?:\s*,?\s*ignoring\s+case)?\s*:?|contains|includes|mentions)\s+(.+)$",
        r,
        re.I,
    )
    if m_ca:
        vals = _parse_value_list(m_ca.group(1), "str", strings)
        return LeafCondition(kw, "contains_any", vals)

    # 3. not_in
    m_nin = re.match(
        r"^(?:not_in|(?:is\s+)?(?:not\s+in|not\s+one\s+of|none\s+of)(?:\s+these)?\s*:?)\s+(.+)$",
        r,
        re.I,
    )
    if m_nin:
        vals = _parse_value_list(
            m_nin.group(1), value_type, strings, strict_unknown=strict_unknown
        )
        return LeafCondition(kw, "not_in", vals)

    # 4. in
    m_in = re.match(
        r"^(?:in|(?:is\s+)?(?:in|one\s+of)(?:\s+these)?\s*:?)\s+(.+)$",
        r,
        re.I,
    )
    if m_in:
        vals = _parse_value_list(
            m_in.group(1), value_type, strings, strict_unknown=strict_unknown
        )
        return LeafCondition(kw, "in", vals)

    # 5. Explicit typed literal mismatch on eq / neq (e.g. `equals the string "7000"`, `equals the number 1`)
    m_neq = re.match(
        r"^(?:!=|(?:is\s+)?not\s+equal\s+to|is\s+something\s+other\s+than|does\s+not\s+equal|is\s+not)\s+(.+)$",
        r,
        re.I,
    )
    if m_neq:
        rhs_tok = m_neq.group(1).strip()
        is_exp, exp_val = _parse_explicit_literal(rhs_tok, strings)
        if is_exp:
            return LeafCondition(kw, "neq", exp_val)
        if value_type != "int":
            val = _parse_typed_literal(rhs_tok, value_type, strings, strict_unknown=strict_unknown)
            return LeafCondition(kw, "neq", val)

    m_eq = re.match(r"^(?:==|=|equals|(?:is\s+)?equal\s+to|is\s+exactly|is)\s+(.+)$", r, re.I)
    if m_eq:
        rhs_tok = m_eq.group(1).strip()
        is_exp, exp_val = _parse_explicit_literal(rhs_tok, strings)
        if is_exp:
            return LeafCondition(kw, "eq", exp_val)

    # 6. Numeric comparisons (for int or unknown)
    if value_type in ("int", None):
        cmp_res = _parse_numeric_comparison(r)
        if cmp_res is not None:
            return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 7. Remaining neq / eq
    if m_neq:
        val = _parse_typed_literal(
            m_neq.group(1), value_type, strings, strict_unknown=strict_unknown
        )
        return LeafCondition(kw, "neq", val)

    if m_eq:
        val = _parse_typed_literal(
            m_eq.group(1), value_type, strings, strict_unknown=strict_unknown
        )
        return LeafCondition(kw, "eq", val)

    return None


# ---------------------------------------------------------------------------
# Stage 5: Atomic predicate parser (Direct keywords + All 93 Registry Facts)
# ---------------------------------------------------------------------------

_DIRECT_KW_RE = re.compile(
    r"^([a-zA-Z][a-zA-Z0-9_]*\.[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)*)\s+(.+)$"
)

_WINDOW_STRIP_RE = re.compile(
    r"\b(?:in\s+the\s+(?:(?:last|past|preceding|previous)\s+)?\d+\s+(?:minutes?|mins?|hours?)"
    r"(?:\s+before\s+this\s+(?:one|event|transaction|payment))?|"
    r"within\s+(?:the\s+(?:last|past|preceding|previous)\s+)?\d+\s+(?:minutes?|mins?|hours?)|"
    r"over\s+the\s+(?:last|past|preceding|previous)\s+\d+\s+(?:minutes?|mins?|hours?))\b",
    re.I,
)

_SMALL_CARD_FILTER_RE = re.compile(
    r"(?:\b(?:of|with|for)\s+(?:(?:an?\s+)?(?:event\.)?amount\s+(?:of\s+)?)?|\b(?:event\.)?amount\s+)"
    r"(?:at\s+most\s+100|100(?:\s*(?:taka|bdt))?\s+or\s+(?:less|fewer|under|below)|"
    r"<=\s*100|no\s+more\s+than\s+100|not\s+more\s+than\s+100|up\s+to\s+100)"
    r"(?:\s*(?:taka|bdt))?\b",
    re.I,
)

_DEV_BIG_FILTER_RE = re.compile(
    r"(?:\b(?:of|with|for)\s+(?:(?:an?\s+)?(?:event\.)?amount\s+(?:of\s+)?)?|\b(?:event\.)?amount\s+)"
    r"(?:at\s+least\s+10,?000|10,?000(?:\s*(?:taka|bdt))?\s+or\s+(?:more|greater|above|over)|"
    r">=\s*10,?000|no\s+less\s+than\s+10,?000|not\s+less\s+than\s+10,?000)"
    r"(?:\s*(?:taka|bdt))?\b",
    re.I,
)

_NEW_PAYEE_FILTER_RE = re.compile(
    r"\b(?:whose|where)\s+(?:(?:the\s+)?(?:payee|counterparty)(?:'s)?\s+|(?:event\.)?counterparty\.)?"
    r"first[_ ]seen\s+is\s+(?:missing(?:\s+or\s+null)?|null(?:\s+or\s+missing)?)\b",
    re.I,
)

_INCLUDE_CURRENT_RE = re.compile(
    r"\b(?:including\s+this(?:\s+(?:one|event|transaction|payment))?|"
    r"current\s+(?:one|event|transaction)\s+also\s+counts|"
    r"with\s+this\s+(?:one|event|transaction|payment)|"
    r"including\s+the\s+current)\b",
    re.I,
)

_EXCLUDE_CURRENT_RE = re.compile(
    r"\b(?:before\s+this\s+(?:one|event|transaction|payment)|excluding\s+this|prior\s+to\s+this)\b",
    re.I,
)

_EVENT_TYPE_MAP: dict[str, str] = {
    "transfer": "TRANSFER",
    "mfs cash-out": "MFS_CASHOUT",
    "mfs cashout": "MFS_CASHOUT",
    "mfs cash out": "MFS_CASHOUT",
    "cash-out": "MFS_CASHOUT",
    "cashout": "MFS_CASHOUT",
    "card payment": "CARD_TXN",
    "card transaction": "CARD_TXN",
    "card txn": "CARD_TXN",
    "bill payment": "BILL_PAY",
    "bill pay": "BILL_PAY",
    "salary credit": "SALARY_CREDIT",
    "remittance": "REMITTANCE_IN",
    "remittance in": "REMITTANCE_IN",
    "login": "LOGIN",
    "sim swap": "SIM_SWAP",
    "password reset": "PASSWORD_RESET",
    "device change": "DEVICE_CHANGE",
    "beneficiary add": "BENEFICIARY_ADD",
}


def _extract_window_minutes(s: str) -> Optional[int]:
    m = re.search(
        r"\b(?:in\s+the\s+(?:(?:last|past|preceding|previous)\s+)?|"
        r"within\s+(?:the\s+(?:last|past|preceding|previous)\s+)?|"
        r"over\s+the\s+(?:last|past|preceding|previous)\s+)(\d+)\s+(minutes?|mins?|hours?)\b",
        s,
        re.I,
    )
    if m:
        n = int(m.group(1))
        unit = m.group(2).lower()
        return n * 60 if unit.startswith("hour") else n
    return None


def _parse_windowed_numeric(
    s: str,
    strings: list[str],
    kw: str,
) -> Optional[ConditionNode]:
    """Strip window phrase from s and parse numeric / missing / typed comparison for kw."""
    low = s.lower()
    if re.search(r"\bis\s+missing(?:\s+or\s+null)?\b|\bis\s+null\b", low):
        return LeafCondition(kw, "is_missing", None)
    if re.search(r"\bis\s+not\s+missing\b|\bis\s+present\b", low):
        return NotCondition(LeafCondition(kw, "is_missing", None))

    stripped = _WINDOW_STRIP_RE.sub("", s)
    # Check explicit typed mismatch (e.g. `equals the string "1"`)
    m_exp = re.search(r"\b(?:equals|equal\s+to|is)\s+(the\s+(?:string|number|boolean)\s+\S+|__STR_\d+__)\b", stripped, re.I)
    if m_exp:
        is_exp, exp_val = _parse_explicit_literal(m_exp.group(1), strings)
        if is_exp:
            return LeafCondition(kw, "eq", exp_val)

    cmp_res = _parse_numeric_comparison(stripped)
    if cmp_res is not None:
        return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]
    return None


def _try_parse_direct_keyword(s: str, strings: list[str]) -> Optional[ConditionNode]:
    """Parse direct keyword expressions like `f.out_count_10m >= 1` or `event.customer.segment == "ELDERLY"`."""
    m = _DIRECT_KW_RE.match(s)
    if not m:
        return None

    kw = m.group(1)
    rest = m.group(2).strip()
    spec: Optional[KeywordSpec] = KEYWORD_REGISTRY.get(kw)
    if spec is None:
        # Per §1.4 & §1.6 item 5: unknown keyword compiles to missing fact (NOT 422!)
        unknown_kw = f"unknown.{kw.replace('.', '_')}"
        node = _parse_predicate_rhs(unknown_kw, rest, None, strings, strict_unknown=True)
        if node is not None:
            return node
        raise CompilationError(f"Unparseable operator/value for unknown keyword {kw!r}: {rest!r}")

    node = _parse_predicate_rhs(kw, rest, spec.value_type, strings)
    if node is not None:
        return node
    raise CompilationError(f"Unparseable operator/value for keyword {kw!r}: {rest!r}")


def _parse_atomic_predicate(s: str, strings: list[str]) -> ConditionNode:
    # 1. Direct keyword reference (e.g. `f.out_count_10m >= 1`, `event.customer.segment == "ELDERLY"`)
    direct = _try_parse_direct_keyword(s, strings)
    if direct is not None:
        return direct

    low = s.lower()

    # 2. Latest string features (check BEFORE mins_since so "password reset method" / "new device" don't collide)
    _latest = r"(?:last|previous|latest|most\s+recent)(?:\s+(?:earlier|prior|previous))?"
    _opt_scope = r"(?:\s+(?:of|for|on)\s+(?:the\s+same|this|the)\s+(?:account|customer))?"
    latest_str_patterns: tuple[tuple[str, re.Pattern[str]], ...] = (
        (
            "f.last_out_memo",
            re.compile(
                rf"^(?:the\s+)?(?:{_latest}\s+(?:outgoing(?:\s+payment)?|transfer\s+or\s+(?:mfs\s+)?cash-?out)(?:'s)?\s+memo|"
                rf"memo\s+(?:of|from)\s+the\s+{_latest}\s+(?:outgoing(?:\s+payment)?|transfer\s+or\s+(?:mfs\s+)?cash-?out)){_opt_scope}\s+(.+)$",
                re.I,
            ),
        ),
        (
            "f.last_memo",
            re.compile(
                rf"^(?:the\s+)?(?:{_latest}\s+(?:transfer(?:'s)?\s+)?memo|"
                rf"memo\s+(?:of|from)\s+the\s+{_latest}\s+transfer){_opt_scope}\s+(.+)$",
                re.I,
            ),
        ),
        (
            "f.last_reset_method",
            re.compile(
                rf"^(?:the\s+)?(?:{_latest}\s+password\s+reset(?:'s)?\s+method|"
                rf"method\s+(?:of|from)\s+the\s+{_latest}\s+password\s+reset){_opt_scope}\s+(.+)$",
                re.I,
            ),
        ),
        (
            "f.new_device",
            re.compile(
                rf"^(?:the\s+)?(?:new\s+device(?:\s+id)?\s+(?:of|from)\s+the\s+{_latest}\s+device\s+change|"
                rf"{_latest}\s+device\s+change(?:'s)?\s+new\s+device(?:\s+id)?){_opt_scope}\s+(.+)$",
                re.I,
            ),
        ),
    )
    for kw, pat in latest_str_patterns:
        m_ls = pat.match(s)
        if m_ls:
            node = _parse_predicate_rhs(kw, m_ls.group(1), "str", strings)
            if node is not None:
                return node

    # 3. Night 0 & common counterparty transfer shorthands (Rule Language p. 8)
    # Note: counterparty.is_new is already missing on non-TRANSFER, so no extra event.type leaf!
    if re.search(
        r"\b(?:it'?s|it\s+is|this\s+is)\s+a\s+transfer\s+to\s+a\s+(?:new\s+)?(?:payee|counterparty)\s+(?:they|this\s+customer|the\s+customer)\s+ha(?:s|ve)\s+never\s+paid\s+before\b",
        low,
    ) or re.search(
        r"\b(?:it'?s|it\s+is|this\s+is)\s+a\s+transfer\s+to\s+a\s+(?:new|first[- ]time)\s+(?:payee|counterparty)\b",
        low,
    ):
        return LeafCondition("counterparty.is_new", "eq", True)

    if re.search(
        r"\b(?:it'?s|it\s+is|this\s+is)\s+a\s+transfer\s+to\s+a\s+confirmed\s+fraud(?:ster)?(?:\s+(?:payee|counterparty))?\b",
        low,
    ):
        return LeafCondition("counterparty.confirmed_fraud", "eq", True)

    # 4. Temporal features: mins_since_* (and built-in counterparty.mins_since_beneficiary_add)
    mins_since_map: tuple[tuple[str, str], ...] = (
        (
            "counterparty.mins_since_beneficiary_add",
            r"\bbeneficiary\s+(?:was\s+added|add(?:ition)?)\b|\badded\s+(?:this\s+)?(?:payee|counterparty)\s+as\s+a\s+beneficiary\b|\bmins?\s+since\s+beneficiary\s+add\b",
        ),
        ("f.mins_since_sim_swap", r"\bsim\s+(?:was\s+swapped|swap)\b"),
        ("f.mins_since_reset", r"\bpassword\s+(?:was\s+reset|reset)\b"),
        ("f.mins_since_device_change", r"\bdevice\s+(?:was\s+changed|change)\b"),
        (
            "f.mins_since_fail",
            rf"\b(?:minutes?|mins?)\s+since\s+(?:the\s+)?{_latest}\s+failed\s+log\s*in\b|\b{_latest}\s+failed\s+log\s*in\s+was\b",
        ),
        (
            "f.mins_since_login",
            rf"\b(?:minutes?|mins?)\s+since\s+(?:the\s+)?{_latest}\s+(?:successful\s+)?log\s*in\b|\b{_latest}\s+(?:successful\s+)?log\s*in\s+was\b",
        ),
        (
            "f.mins_since_out",
            rf"\b(?:minutes?|mins?)\s+since\s+(?:the\s+)?{_latest}\s+(?:outgoing(?:\s+payment)?|money[- ]?out)\b|\b{_latest}\s+outgoing\s+payment\s+was\b",
        ),
    )
    for kw, pat in mins_since_map:
        if re.search(pat, low):
            if re.search(r"\bis\s+missing(?:\s+or\s+null)?\b|\bno\s+prior\b|\bnever\b", low):
                return LeafCondition(kw, "is_missing", None)
            if re.search(r"\bis\s+not\s+missing\b|\bis\s+present\b", low):
                return NotCondition(LeafCondition(kw, "is_missing", None))
            cmp_res = _parse_numeric_comparison(s)
            if cmp_res is not None:
                return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 5. Temporal features: windowed f.* features (unknown windows -> unknown.<slug>, NOT 422!)
    win = _extract_window_minutes(s)

    # 5a. Outgoing transfers to new payees sum: f.out_new_sum_90m
    if win is not None and re.search(r"\b(?:transfers?|outgoing)\b", low) and (
        re.search(
            r"\bto\s+(?:new\s+(?:payees?|counterpart(?:y|ies))|"
            r"(?:payees?|counterpart(?:y|ies))\s+(?:they|this\s+customer|the\s+customer)?\s*never\s+paid\s+before)\b",
            low,
        )
        or _NEW_PAYEE_FILTER_RE.search(s)
    ):
        kw = "f.out_new_sum_90m" if win == 90 else f"unknown.out_new_sum_{win}m"
        cleaned_new = _NEW_PAYEE_FILTER_RE.sub("", s)
        node = _parse_windowed_numeric(cleaned_new, strings, kw)
        if node is not None:
            return node

    # 5b. Failed logins: f.dev_fail_30m, f.failed_25m, f.failed_logins_{20,30,45,60}m
    if re.search(r"\bfailed\s+(?:to\s+log\s*in|log\s*ins?)\b", low):
        is_device = bool(
            re.search(
                r"\b(?:of|on|from|for|with|using)\s+(?:this|the(?:\s+same)?|same)\s+device\b|"
                r"\b(?:this|the(?:\s+same)?|same)\s+device(?:'s)?\b|"
                r"\bdevice(?:'s)?\s+failed\s+log\s*ins?\b",
                low,
            )
        )
        if is_device:
            kw = "f.dev_fail_30m" if win == 30 else f"unknown.dev_fail_{win or 0}m"
        else:
            failed_map = {
                20: "f.failed_logins_20m",
                25: "f.failed_25m",
                30: "f.failed_logins_30m",
                45: "f.failed_logins_45m",
                60: "f.failed_logins_60m",
            }
            kw = failed_map.get(win, f"unknown.failed_logins_{win or 0}m") if win is not None else "unknown.failed_logins"
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    # 5c. Outgoing payments count / sum:
    #     f.out_count_{10,15,20,25,30}m, f.out_cnt_60m,
    #     f.out_sum_{15,30,60,90}m, f.out_sum_30m_inc
    if re.search(r"\boutgoing\s+(?:payments?|transactions?|money)\b|\btotal\s+outgoing\b", low):
        is_sum = bool(re.search(r"\b(?:total|sum|amount|volume|taka|bdt)\b", low))
        is_inc = bool(_INCLUDE_CURRENT_RE.search(low))
        if is_sum:
            if is_inc:
                kw = "f.out_sum_30m_inc" if win == 30 else f"unknown.out_sum_{win or 0}m_inc"
            else:
                sum_map = {
                    15: "f.out_sum_15m",
                    30: "f.out_sum_30m",
                    60: "f.out_sum_60m",
                    90: "f.out_sum_90m",
                }
                kw = sum_map.get(win, f"unknown.out_sum_{win or 0}m") if win is not None else "unknown.out_sum"
        else:
            cnt_map = {
                10: "f.out_count_10m",
                15: "f.out_count_15m",
                20: "f.out_count_20m",
                25: "f.out_count_25m",
                30: "f.out_count_30m",
                60: "f.out_cnt_60m",
            }
            kw = cnt_map.get(win, f"unknown.out_count_{win or 0}m") if win is not None else "unknown.out_count"
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    # 5d. Card features: f.small_card_10m, f.card_max_{30,120}m, f.card_cnt_5m, f.card_count_10m, f.card_txn_15m, f.card_30m
    if re.search(r"\bsmall\s+card\s+(?:transactions?|payments?|txns?)\b", low) or (
        re.search(r"\bcard\s+(?:transactions?|payments?|txns?)\b", low) and _SMALL_CARD_FILTER_RE.search(s)
    ):
        w = win if win is not None else 10
        kw = "f.small_card_10m" if w == 10 else f"unknown.small_card_{w}m"
        cleaned_small = _SMALL_CARD_FILTER_RE.sub("", s)
        node = _parse_windowed_numeric(cleaned_small, strings, kw)
        if node is not None:
            return node

    if re.search(
        r"\b(?:largest|max(?:imum)?|biggest|highest)\s+(?:(?:earlier|prior|previous)\s+)?"
        r"(?:(?:event\.)?amount\s+(?:among|of|over)\s+(?:(?:earlier|prior|previous)\s+)?)?"
        r"card\s+(?:transactions?|payments?|txns?)\b",
        low,
    ):
        max_card_map = {30: "f.card_max_30m", 120: "f.card_max_120m"}
        kw = max_card_map.get(win, f"unknown.card_max_{win or 0}m") if win is not None else "unknown.card_max"
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    if win is not None and re.search(r"\bcard\s+(?:transactions?|payments?|txns?)\b", low):
        card_cnt_map = {
            5: "f.card_cnt_5m",
            10: "f.card_count_10m",
            15: "f.card_txn_15m",
            30: "f.card_30m",
        }
        kw = card_cnt_map.get(win, f"unknown.card_count_{win}m")
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    # 5e. Bill payments: f.bills_20m
    if win is not None and re.search(r"\bbill\s+payments?\b", low):
        kw = "f.bills_20m" if win == 20 else f"unknown.bills_{win}m"
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    # 5e2. Device large transfers/cash-outs: f.dev_big_60m (check BEFORE MFS cash-out count so 60m cash-out doesn't steal it)
    if re.search(
        r"\b(?:large|big)\s+(?:transfers?|cash-?outs?|payments?|outgoing)\b.*\bdevice\b|"
        r"\bdevice\b.*\b(?:large|big)\s+(?:transfers?|cash-?outs?|payments?)\b",
        low,
    ) or (
        re.search(r"\bdevice\b", low)
        and _DEV_BIG_FILTER_RE.search(s)
        and re.search(r"\b(?:transfers?|cash-?outs?|payments?|outgoing)\b", low)
    ):
        w = win if win is not None else 60
        kw = "f.dev_big_60m" if w == 60 else f"unknown.dev_big_{w}m"
        cleaned_big = _DEV_BIG_FILTER_RE.sub("", s)
        node = _parse_windowed_numeric(cleaned_big, strings, kw)
        if node is not None:
            return node

    # 5f. MFS cash-outs: f.agents_90m, f.cash_max_45m, f.cashouts_10m, f.cash_count_60m
    if re.search(r"\b(?:distinct|different|unique)\s+(?:mfs\s+)?agents?\b", low):
        w = win if win is not None else 90
        kw = "f.agents_90m" if w == 90 else f"unknown.agents_{w}m"
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    if re.search(
        r"\b(?:largest|max(?:imum)?|biggest|highest)\s+(?:(?:earlier|prior|previous)\s+)?"
        r"(?:(?:event\.)?amount\s+(?:among|of|over)\s+(?:(?:earlier|prior|previous)\s+)?)?"
        r"(?:mfs\s+)?cash-?outs?\b",
        low,
    ):
        w = win if win is not None else 45
        kw = "f.cash_max_45m" if w == 45 else f"unknown.cash_max_{w}m"
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    if win is not None and re.search(r"\b(?:mfs\s+)?cash-?outs?\b", low):
        cash_map = {10: "f.cashouts_10m", 60: "f.cash_count_60m"}
        kw = cash_map.get(win, f"unknown.cashouts_{win}m")
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    # 5g. Distinct senders / payers to payee: f.senders_15m, f.cp_senders_30m, f.payers_60m, f.senders_to_cp_60m
    if re.search(r"\b(?:distinct|different|unique)\s+(?:senders?|payers?|accounts?)\b", low) and re.search(
        r"\b(?:to\s+(?:this|the(?:\s+same)?|same)\s+(?:payee|counterparty)|paid\s+(?:this|the(?:\s+same)?|same)\s+(?:payee|counterparty)|senders?|payers?)\b",
        low,
    ):
        if win == 15:
            kw = "f.senders_15m"
        elif win == 30:
            kw = "f.cp_senders_30m"
        elif win == 60:
            if _INCLUDE_CURRENT_RE.search(low):
                kw = "f.senders_to_cp_60m"
            elif _EXCLUDE_CURRENT_RE.search(low):
                kw = "f.payers_60m"
            else:
                kw = "f.senders_to_cp_60m"
        else:
            kw = f"unknown.senders_{win or 0}m"
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    # 5h. Device & customer windowed features: f.dev_people_60m, f.devices_60m, f.tr_max_60m, f.cust_amt_60m
    if re.search(
        r"\b(?:distinct|different|unique)\s+(?:customers?|people|accounts?)\s+"
        r"(?:on|using|from|of|sharing)\s+(?:this|the(?:\s+same)?|same)\s+device\b",
        low,
    ):
        w = win if win is not None else 60
        kw = "f.dev_people_60m" if w == 60 else f"unknown.dev_people_{w}m"
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    if re.search(r"\b(?:distinct|different|unique)\s+devices?\b", low):
        w = win if win is not None else 60
        kw = "f.devices_60m" if w == 60 else f"unknown.devices_{w}m"
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    if re.search(
        r"\b(?:largest|max(?:imum)?|biggest|highest)\s+(?:(?:earlier|prior|previous)\s+)?"
        r"(?:(?:event\.)?amount\s+(?:among|of|over)\s+(?:(?:earlier|prior|previous)\s+)?)?"
        r"transfers?\b",
        low,
    ):
        w = win if win is not None else 60
        kw = "f.tr_max_60m" if w == 60 else f"unknown.tr_max_{w}m"
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    if win is not None and (
        re.search(r"\bcustomer(?:'s)?\s+(?:total\s+)?(?:transfer|login|combined)\s+amount\b", low)
        or (
            re.search(r"\b(?:sum|total)\b", low)
            and re.search(r"\b(?:transfers?\s+or\s+log\s*ins?|log\s*ins?\s+or\s+transfers?)\b", low)
            and re.search(r"\bcustomer\b", low)
        )
    ):
        kw = "f.cust_amt_60m" if win == 60 else f"unknown.cust_amt_{win}m"
        node = _parse_windowed_numeric(s, strings, kw)
        if node is not None:
            return node

    # 6. Built-in facts (all 8 official keywords)
    # 6a. counterparty.is_new (including explicit predicate phrasing like "whether the payee is new equals the number 1")
    m_cp_new_pred = re.match(
        r"^(?:whether\s+)?(?:the\s+)?(?:payee|counterparty)\s+is\s+new\s+(.+)$",
        s,
        re.I,
    )
    if m_cp_new_pred:
        node = _parse_predicate_rhs("counterparty.is_new", m_cp_new_pred.group(1), "bool", strings)
        if node is not None:
            return node

    if re.search(
        r"\b(?:payee|counterparty)\b.*\b(?:never\s+paid\s+before|is\s+new|first[- ]time)\b|\bnew\s+(?:payee|counterparty)\b",
        low,
    ):
        return LeafCondition("counterparty.is_new", "eq", True)
    if re.search(
        r"\b(?:known|existing)\s+(?:payee|counterparty)\b|\b(?:payee|counterparty)\s+is\s+not\s+new\b",
        low,
    ):
        return LeafCondition("counterparty.is_new", "eq", False)

    # 6b. counterparty.first_seen_days
    if re.search(
        r"\bdays\s+(?:ago|since)\b.*\bfirst\s+paid\s+(?:this|the)\s+(?:payee|counterparty)\b|"
        r"\bfirst\s+paid\s+(?:this|the)\s+(?:payee|counterparty)\b.*\bdays?\b|"
        r"\b(?:payee|counterparty)\s+first\s+seen\s+days\b",
        low,
    ):
        if re.search(r"\bis\s+missing(?:\s+or\s+null)?\b", low):
            return LeafCondition("counterparty.first_seen_days", "is_missing", None)
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("counterparty.first_seen_days", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 6c. counterparty.confirmed_fraud
    m_cf_pred = re.match(
        r"^(?:whether\s+)?(?:the\s+)?(?:payee|counterparty)\s+is\s+(?:a\s+)?confirmed\s+fraud(?:ster)?\s+(.+)$",
        s,
        re.I,
    )
    if m_cf_pred:
        node = _parse_predicate_rhs("counterparty.confirmed_fraud", m_cf_pred.group(1), "bool", strings)
        if node is not None:
            return node

    if re.search(
        r"\bconfirmed\s+(?:this\s+(?:payee|counterparty)\s+as\s+a\s+)?fraud(?:ster)?\b|"
        r"\bflagged\s+as\s+fraud\b|"
        r"\bknown\s+fraud(?:ster)?\s+(?:payee|counterparty)\b",
        low,
    ):
        val = not bool(re.search(r"\bnot\b", low))
        return LeafCondition("counterparty.confirmed_fraud", "eq", val)

    # 6d. txn.geo_is_home
    m_geo_home_pred = re.match(
        r"^(?:whether\s+)?(?:the\s+)?(?:location\s+matches\s+the\s+customer'?s\s+home(?:\s+(?:city|location|geo))?|geo\s+is\s+home)\s+(.+)$",
        s,
        re.I,
    )
    if m_geo_home_pred:
        node = _parse_predicate_rhs("txn.geo_is_home", m_geo_home_pred.group(1), "bool", strings)
        if node is not None:
            return node

    if re.search(
        r"\b(?:geo|location)\s+(?:mismatch|does\s+not\s+match\s+(?:the\s+customer'?s\s+)?home|differs?\s+from\s+home|is\s+different\s+from\s+home|is\s+outside\s+(?:the\s+customer'?s\s+)?home)\b|"
        r"\bnot\s+from\s+the\s+customer'?s\s+home\s+(?:city|location|geo)\b",
        low,
    ):
        return LeafCondition("txn.geo_is_home", "eq", False)

    if re.search(
        r"\b(?:geo|location)\s+(?:is\s+(?:the\s+customer'?s\s+)?home|matches?\s+(?:the\s+customer'?s\s+)?home)\b|"
        r"\bfrom\s+the\s+customer'?s\s+home\s+(?:city|location|geo)\b|"
        r"\bgeo\s+is\s+home\b",
        low,
    ):
        return LeafCondition("txn.geo_is_home", "eq", True)

    # 6e. txn.hour
    if re.search(
        r"\b(?:hour\s+in\s+dhaka|dhaka\s+(?:clock\s+)?hour|hour\s+of\s+(?:the\s+)?(?:transaction|day)|local\s+hour)\b",
        low,
    ):
        if re.search(r"\bis\s+missing(?:\s+or\s+null)?\b", low):
            return LeafCondition("txn.hour", "is_missing", None)
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("txn.hour", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 6f. txn.amount_pct_of_monthly_avg
    if re.search(
        r"\b(?:percentage|percent|%)\s+of\s+(?:the\s+)?(?:customer'?s\s+)?(?:average|avg)\s+monthly\s+out(?:going)?\b",
        low,
    ):
        if re.search(r"\bis\s+missing(?:\s+or\s+null)?\b", low):
            return LeafCondition("txn.amount_pct_of_monthly_avg", "is_missing", None)
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("txn.amount_pct_of_monthly_avg", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 6g. account.balance
    if re.search(
        r"\b(?:account(?:'s)?\s+(?:available\s+)?balance|available\s+balance|what\s+the\s+customer\s+could\s+still\s+spend)\b",
        low,
    ):
        if re.search(r"\bis\s+missing(?:\s+or\s+null)?\b", low):
            return LeafCondition("account.balance", "is_missing", None)
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("account.balance", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 7. Event numeric fields (all using official event.* prefix!)
    if re.search(r"\b(?:inactive|dormant|last\s+active)\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("event.customer.last_active_days", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\baccount\s+age\b|\baccount\s+is\s+(?:older|younger|less|more)\s+than\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("event.customer.account_age_days", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\b(?:average|avg)\s+monthly\s+out(?:going)?\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("event.customer.avg_monthly_out", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\bref(?:erence)?\s+seq(?:uence)?\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("event.ref_seq", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # Event amount (check explicit typed mismatch like `the amount equals the string "7000"` first!)
    m_amt = re.match(r"^(?:the\s+)?(?:event\s+|transaction\s+|transfer\s+)?amount\s+(.+)$", s, re.I)
    if m_amt:
        node = _parse_predicate_rhs("event.amount", m_amt.group(1), "int", strings)
        if node is not None:
            return node
    if re.search(r"\bamount\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("event.amount", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 8. Event boolean field: event.success
    m_succ = re.match(r"^(?:the\s+)?(?:login\s+|event\s+)?success\s+(.+)$", s, re.I)
    if m_succ:
        node = _parse_predicate_rhs("event.success", m_succ.group(1), "bool", strings)
        if node is not None:
            return node

    # 9. Event string fields (all 36 event.* fields!)
    str_field_patterns: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("event.memo", re.compile(r"^(?:the\s+)?(?:event\s+|transfer\s+|transaction\s+)?memo\s+(.+)$", re.I)),
        ("event.rail", re.compile(r"^(?:the\s+)?(?:transfer\s+|payment\s+)?rail\s+(.+)$", re.I)),
        ("event.entry_mode", re.compile(r"^(?:the\s+)?entry\s+mode\s+(.+)$", re.I)),
        ("event.biller_category", re.compile(r"^(?:the\s+)?biller\s+category\s+(.+)$", re.I)),
        ("event.customer.id", re.compile(r"^(?:the\s+)?customer(?:'s)?\s+id\s+(.+)$", re.I)),
        ("event.customer.segment", re.compile(r"^(?:the\s+)?customer(?:'s)?\s+segment\s+(.+)$", re.I)),
        ("event.customer.age_band", re.compile(r"^(?:the\s+)?customer(?:'s)?\s+age\s+band\s+(.+)$", re.I)),
        ("event.customer.home_geo", re.compile(r"^(?:the\s+)?customer(?:'s)?\s+home\s+(?:geo|location|city)\s+(.+)$", re.I)),
        ("event.counterparty.account_id", re.compile(r"^(?:the\s+)?(?:payee|counterparty)(?:'s)?\s+account(?:\s+id)?\s+(.+)$", re.I)),
        ("event.counterparty.bank", re.compile(r"^(?:the\s+)?(?:payee|counterparty)(?:'s)?\s+bank\s+(.+)$", re.I)),
        ("event.counterparty.name", re.compile(r"^(?:the\s+)?(?:payee|counterparty)(?:'s)?\s+name\s+(.+)$", re.I)),
        ("event.counterparty.first_seen", re.compile(r"^(?:the\s+)?(?:payee|counterparty)(?:'s)?\s+first\s+seen\s+(.+)$", re.I)),
        ("event.beneficiary.account_id", re.compile(r"^(?:the\s+)?beneficiary(?:'s)?\s+account(?:\s+id)?\s+(.+)$", re.I)),
        ("event.beneficiary.bank", re.compile(r"^(?:the\s+)?beneficiary(?:'s)?\s+bank\s+(.+)$", re.I)),
        ("event.beneficiary.name", re.compile(r"^(?:the\s+)?beneficiary(?:'s)?\s+name\s+(.+)$", re.I)),
        ("event.merchant.id", re.compile(r"^(?:the\s+)?merchant(?:'s)?\s+id\s+(.+)$", re.I)),
        ("event.merchant.category", re.compile(r"^(?:the\s+)?merchant(?:'s)?\s+category\s+(.+)$", re.I)),
        ("event.merchant.country", re.compile(r"^(?:the\s+)?merchant(?:'s)?\s+country\s+(.+)$", re.I)),
        ("event.account_id", re.compile(r"^(?:the\s+)?account\s+id\s+(.+)$", re.I)),
        ("event.agent_id", re.compile(r"^(?:the\s+)?agent(?:\s+id)?\s+(.+)$", re.I)),
        ("event.card_id", re.compile(r"^(?:the\s+)?card(?:\s+id)?\s+(.+)$", re.I)),
        ("event.device_id", re.compile(r"^(?:the\s+)?device(?:\s+id)?\s+(.+)$", re.I)),
        ("event.old_device_id", re.compile(r"^(?:the\s+)?old\s+device(?:\s+id)?\s+(.+)$", re.I)),
        ("event.new_device_id", re.compile(r"^(?:the\s+)?new\s+device(?:\s+id)?\s+(.+)$", re.I)),
        ("event.source_country", re.compile(r"^(?:the\s+)?source\s+country\s+(.+)$", re.I)),
        ("event.source", re.compile(r"^(?:the\s+)?(?:remittance\s+)?source\s+(.+)$", re.I)),
        ("event.method", re.compile(r"^(?:the\s+)?(?:reset\s+)?method\s+(.+)$", re.I)),
        ("event.verdict", re.compile(r"^(?:the\s+)?(?:analyst\s+)?verdict\s+(.+)$", re.I)),
        ("event.geo", re.compile(r"^(?:the\s+)?(?:event\s+|transaction\s+)?(?:geo|location|city)\s+(.+)$", re.I)),
        ("event.type", re.compile(r"^(?:the\s+)?(?:event|transaction)\s+type\s+(.+)$", re.I)),
    )
    for kw, pat in str_field_patterns:
        m_sf = pat.match(s)
        if m_sf:
            node = _parse_predicate_rhs(kw, m_sf.group(1), "str", strings)
            if node is not None:
                return node

    # 10. Event type phrasings ("it's a transfer", "it is an MFS cash-out")
    m_ev = re.match(
        r"^(?:it'?s|it\s+is|this\s+is|the\s+event\s+is)\s+(?:an?\s+)?(transfer|mfs\s+cash-?out|cash-?out|cashout|card\s+payment|card\s+transaction|card\s+txn|bill\s+payment|bill\s+pay|salary\s+credit|remittance(?:\s+in)?|login|sim\s+swap|password\s+reset|device\s+change|beneficiary\s+add)$",
        low,
    )
    if m_ev:
        canonical = _EVENT_TYPE_MAP[re.sub(r"\s+", " ", m_ev.group(1).strip())]
        return LeafCondition("event.type", "eq", canonical)

    # 11. Online card shorthand
    if re.fullmatch(r"(?:it'?s|it\s+is|this\s+is)?\s*(?:an?\s+)?online\s+card\s+(?:transaction|payment)", low):
        return AllCondition(
            (
                LeafCondition("event.type", "eq", "CARD_TXN"),
                LeafCondition("event.entry_mode", "eq", "ONLINE"),
            )
        )

    # 12. Customer segment shorthand ("the customer is elderly" / "the customer is a student")
    m_seg = re.match(
        r"^(?:the\s+)?customer\s+is\s+(?:an?\s+)?(student|salaried|business|elderly|expat_family|general)(?:\s+customer)?$",
        low,
    )
    if m_seg:
        return LeafCondition("event.customer.segment", "eq", m_seg.group(1).upper())

    # 12b. Customer age band shorthand (§1.7 p. 7: "aged 60 or more" -> "60+", "aged 18 to 25" -> "18-25")
    m_age_plus = re.match(
        r"^(?:(?:the\s+)?customer\s+(?:is\s+)?)?(not\s+)?aged\s+(\d+)\s*(?:\+|or\s+(?:more|older|above|over))$",
        low,
    )
    if m_age_plus:
        op = "neq" if m_age_plus.group(1) else "eq"
        return LeafCondition("event.customer.age_band", op, f"{m_age_plus.group(2)}+")

    m_age_range = re.match(
        r"^(?:(?:the\s+)?customer\s+(?:is\s+)?)?(not\s+)?aged\s+(\d+)\s*(?:to|-|–)\s*(\d+)$",
        low,
    )
    if m_age_range:
        op = "neq" if m_age_range.group(1) else "eq"
        return LeafCondition("event.customer.age_band", op, f"{m_age_range.group(2)}-{m_age_range.group(3)}")

    # 13. Undefined concept fallback (§1.4 p. 4, §1.6 item 5 p. 6):
    #     If the clause has a valid operator/comparison/typed-literal structure on an
    #     undefined concept (e.g. "the risk score is 80 or more", "credit score is missing"),
    #     compile to `unknown.<slug>` so it evaluates as missing at runtime (NOT 422!).
    unknown_node = _try_parse_unknown_concept_predicate(s, strings)
    if unknown_node is not None:
        return unknown_node

    raise CompilationError(f"Unparseable condition clause: {s!r}")


_UNKNOWN_SPLIT_RE = re.compile(
    r"^(.+?)\s+("
    r"(?:is\s+missing(?:\s+or\s+null)?|is\s+null(?:\s+or\s+missing)?|is\s+not\s+missing(?:\s+or\s+null)?|is\s+present|is\s+not\s+present|is\s+not\s+null)$|"
    r"(?:contains_any|contains\s+any\s+of|contains|includes|mentions)\s+.+$|"
    r"(?:not_in|(?:is\s+)?(?:not\s+in|not\s+one\s+of|none\s+of))\s+.+$|"
    r"(?:in|(?:is\s+)?(?:in|one\s+of))\s+.+$|"
    r"(?:>=|<=|!=|==|=|>|<)\s*.+$|"
    r"(?:(?:is\s+)?not\s+equal\s+to|is\s+something\s+other\s+than|does\s+not\s+equal|equals|(?:is\s+)?equal\s+to|is\s+exactly)\s+.+$|"
    r"is\s+(?:at\s+least|at\s+most|more\s+than|greater\s+than|less\s+than|fewer\s+than|over|under|above|below|higher\s+than|lower\s+than|-?[\d,]+|__STR_\d+__|true\b|false\b|the\s+(?:number|string|boolean)\s+).+$"
    r")",
    re.I,
)


def _try_parse_unknown_concept_predicate(s: str, strings: list[str]) -> Optional[ConditionNode]:
    """Parse an undefined concept with a valid operator/value into LeafCondition('unknown.<slug>', ...)."""
    m = _UNKNOWN_SPLIT_RE.match(s)
    if not m:
        return None
    subj = m.group(1).strip()
    rhs = m.group(2).strip()
    if not subj:
        return None
    unknown_kw = _make_unknown_slug(subj)
    try:
        return _parse_predicate_rhs(unknown_kw, rhs, None, strings, strict_unknown=True)
    except CompilationError:
        return None


# ---------------------------------------------------------------------------
# Full single-rule compilation pipeline
# ---------------------------------------------------------------------------


def _compile_rule_text(
    text: str,
) -> tuple[ConditionNode, RuleOutcome, bool, tuple[str, ...]]:
    masked, strings = _mask_quoted_strings(text.strip())

    # 1. Extract stop directive (mandatory)
    stop_flag, without_stop = _extract_stop_flag(masked)
    if stop_flag is None:
        raise CompilationError(f"Missing stop/continue directive in rule: {text!r}")

    # 2. Split into condition and outcome clauses
    cond_text, outcome_text = _split_condition_and_outcome(without_stop)

    # 3. Parse outcome
    outcome = _parse_outcome(outcome_text)

    # 4. Strip known explanatory parentheticals from condition text and parse AST
    cond_clean = _EXPLANATORY_PARENS_RE.sub("", cond_text).strip()
    condition = _parse_condition(cond_clean, strings)

    # 5. Validate AST depth
    depth = ast_depth(condition)
    if depth > MAX_AST_DEPTH:
        raise CompilationError(
            f"Rule AST depth {depth} exceeds maximum allowed depth {MAX_AST_DEPTH}"
        )

    referenced_facts = collect_referenced_facts(condition)
    return condition, outcome, stop_flag, referenced_facts
