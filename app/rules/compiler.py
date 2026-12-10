"""Deterministic constrained-English rule compiler for Night Watch.

Compiles ruleset dicts from SESSION_START / RULES_UPDATE into canonical
CompiledRuleset ASTs (app/rules/ast_schema.py) validated against the single
canonical Keyword Registry (app/features/keyword_registry.py).

Design guarantees:
- 100% deterministic, zero LLM calls, O(rule_length) parsing with LRU caching.
- Raises CompilationError (HTTP 422 COMPILATION_FAILED) on any malformed
  ruleset structure, unknown keyword, unparseable condition, missing/ambiguous
  decision, reason, or stop directive, or AST depth exceeding MAX_AST_DEPTH.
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
# Single-quoted literal only when not preceded by a word char (avoids customer's, don't, it's)
_SINGLE_QUOTE_RE = re.compile(r"(?<!\w)'([^']+)'(?!\w)")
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
    # Strip trailing stop sentence (e.g. ". Once that matches, don't check any further rules.")
    parts = re.split(r"\.\s+", cleaned)
    if len(parts) > 1:
        kept_parts: list[str] = []
        for part in parts:
            if any(p.search(part) for p in _STOP_TRUE_PATTERNS + _STOP_FALSE_PATTERNS):
                continue
            kept_parts.append(part)
        if kept_parts:
            cleaned = ". ".join(kept_parts)

    # Also strip inline stop clauses (e.g. ", and don't check any further rules")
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
    depth = 0
    for m in pattern.finditer(text):
        # Compute depth up to m.start()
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
        # Prefer explicit ", then " or " then " at depth 0
        m_then = _find_top_level_keyword(rest, re.compile(r"(?:,\s*|\s+)then\s+", re.I))
        if m_then:
            cond_part = rest[: m_then.start()].strip().rstrip(",").strip()
            out_part = rest[m_then.end() :].strip()
            return cond_part, out_part

        # Fallback: comma followed by an outcome verb at depth 0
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
    # Remove NONE if a specific fraud reason was also matched (e.g. "not none")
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

# Explanatory parentheticals that describe a concept rather than grouping boolean logic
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

# Phrases where "or" is part of a numeric comparator, NOT a boolean combinator
_COMPARATOR_OR_FOLLOW_RE = re.compile(
    r"^(?:more|less|fewer|greater|higher|lower|above|below|equal|older|younger)\b",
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
    """Split condition text on top-level boolean 'and' or 'or'.

    Respects:
    - Parentheses (...) and brackets [...]
    - Comparator phrases like 'or more', 'or less', 'or fewer'
    - 'either ... or ...' grouping when splitting 'or' (does not split 'or' inside 'either')
    - Inline value lists like `contains __STR_0__ or __STR_1__`
    """
    if op == "and":
        sep_re = re.compile(r"(?:,\s+and\s+|\s+and\s+)", re.I)
    else:
        sep_re = re.compile(r"(?:,\s+or\s+|\s+or\s+)", re.I)

    parts: list[str] = []
    last_idx = 0
    paren_depth = 0
    bracket_depth = 0
    either_depth = 0

    # Pre-find all 'either' word boundaries at depth 0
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
            # Track 'either' keyword
            m_either = re.match(r"\beither\b", s[i:], re.I)
            if m_either and (i == 0 or not s[i - 1].isalnum()):
                either_depth += 1
                i += m_either.end()
                continue

            m_sep = sep_re.match(s, i)
            if m_sep:
                after = s[m_sep.end() :].lstrip()
                if op == "or":
                    # Skip comparator "or more" / "or less"
                    if _COMPARATOR_OR_FOLLOW_RE.match(after):
                        i = m_sep.end()
                        continue
                    # Skip "or" belonging to an open "either"
                    if either_depth > 0:
                        either_depth = max(0, either_depth - 1)
                        i = m_sep.end()
                        continue
                    # Skip "or" inside a value list like: contains __STR_0__ or __STR_1__
                    if re.match(r"^__STR_\d+__(?:\s*(?:,|\bor\b|$))", after, re.I):
                        before_chunk = s[last_idx : m_sep.start()]
                        if re.search(r"\b(?:contains|includes|mentions|in|one\s+of)\b", before_chunk, re.I):
                            i = m_sep.end()
                            continue

                if op == "and":
                    # Do not split an 'and' that sits inside a 'between X and Y' or similar
                    # If we're splitting on ', and ' after an 'either ... or ...', reset either_depth
                    if m_sep.group(0).lstrip().startswith(","):
                        either_depth = 0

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
                # Do not split commas inside a value list like `contains __STR_0__, __STR_1__`
                after = s[m_sep.end() :].lstrip()
                before = s[last_idx : m_sep.start()]
                if re.match(r"^__STR_\d+__", after) and re.search(
                    r"\b(?:contains|includes|mentions|in|one\s+of)\b", before, re.I
                ):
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

    # 1. Explicit ALL header ("three things come together: ...", "all of the following: ...")
    m_all_hdr = _ALL_HEADER_RE.match(s)
    if m_all_hdr:
        body = s[m_all_hdr.end() :].strip()
        items = _split_header_list(body, "all")
        if not items:
            raise CompilationError(f"Empty list after ALL header: {text!r}")
        return _flatten_all([_parse_condition(item, strings) for item in items])

    # 2. Explicit ANY header ("any of the following: ...", "at least one of the following: ...")
    m_any_hdr = _ANY_HEADER_RE.match(s)
    if m_any_hdr:
        body = s[m_any_hdr.end() :].strip()
        items = _split_header_list(body, "any")
        if not items:
            raise CompilationError(f"Empty list after ANY header: {text!r}")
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
    m_not = re.match(r"^(?:it\s+is\s+not\s+the\s+case\s+that|it'?s\s+not\s+the\s+case\s+that|not)\s+(.+)$", s, re.I)
    if m_not:
        return NotCondition(_parse_condition(m_not.group(1), strings))

    # 8. Atomic predicate (direct keyword syntax or constrained-English clause)
    return _parse_atomic_predicate(s, strings)


# ---------------------------------------------------------------------------
# Stage 4: Atomic predicate parser (Direct keywords + Constrained English)
# ---------------------------------------------------------------------------


def _parse_int_literal(raw: str) -> int:
    cleaned = raw.strip().replace(",", "")
    if not re.fullmatch(r"-?\d+", cleaned):
        raise CompilationError(f"Expected integer literal, got: {raw!r}")
    return int(cleaned)


def _parse_typed_literal(raw: str, value_type: str, strings: list[str]) -> Any:
    tok = raw.strip()
    if value_type == "int":
        return _parse_int_literal(tok)
    if value_type == "bool":
        low = tok.lower()
        if low == "true":
            return True
        if low == "false":
            return False
        raise CompilationError(f"Expected boolean literal, got: {raw!r}")
    if value_type == "str":
        unmasked = _unmask_string_token(tok, strings)
        if unmasked is not None:
            return unmasked
        return tok
    raise CompilationError(f"Unsupported value type {value_type!r}")


def _parse_value_list(raw: str, value_type: str, strings: list[str]) -> list[Any]:
    s = raw.strip()
    if (s.startswith("[") and s.endswith("]")) or (s.startswith("(") and s.endswith(")")):
        s = s[1:-1].strip()
    if not s:
        return []
    # Split on ", or ", ", and ", " or ", or ","
    items = re.split(r"\s*,\s*(?:or|and)\s+|\s+or\s+|\s*,\s*", s, flags=re.I)
    result: list[Any] = []
    for item in items:
        item = item.strip()
        if not item:
            continue
        result.append(_parse_typed_literal(item, value_type, strings))
    return result


def _parse_numeric_comparison(fragment: str) -> Optional[tuple[str, int]]:
    """Parse an English or symbolic numeric comparison fragment into (op, int_value)."""
    s = fragment.strip()
    # Symbolic operators first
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

    # English phrasings (order matters: check 'or more'/'or less' before bare numbers)
    unit = r"(?:\s*(?:Taka|BDT|minutes?|mins?|days?|times?|hours?|%|percent|x|outgoing\s+payments?|payments?|transactions?|credits?|cash-?outs?|merchants?|payees?|senders?|accounts?|customers?))?"
    eng_patterns: tuple[tuple[str, str], ...] = (
        ("lte", rf"(-?[\d,]+){unit}\s+ago\s+or\s+less\b"),
        ("gte", rf"(-?[\d,]+){unit}\s+ago\s+or\s+more\b"),
        ("gte", rf"(-?[\d,]+){unit}\s+or\s+(?:more|greater|higher|above)\b"),
        ("lte", rf"(-?[\d,]+){unit}\s+or\s+(?:less|fewer|lower|below)\b"),
        ("gte", rf"\b(?:at\s+least|no\s+less\s+than|not\s+less\s+than)\s+(-?[\d,]+)\b"),
        ("lte", rf"\b(?:at\s+most|no\s+more\s+than|not\s+more\s+than|within(?:\s+the\s+last)?|in\s+the\s+last)\s+(-?[\d,]+)\b"),
        ("gt", rf"\b(?:more\s+than|greater\s+than|over|above|exceeds?|exceeding|higher\s+than|older\s+than)\s+(-?[\d,]+)\b"),
        ("lt", rf"\b(?:less\s+than|fewer\s+than|under|below|lower\s+than|younger\s+than)\s+(-?[\d,]+)\b"),
        ("neq", rf"\b(?:not\s+equal\s+to|is\s+not)\s+(-?[\d,]+)\b"),
        ("eq", rf"\b(?:exactly|equal\s+to|equals|is)\s+(-?[\d,]+)\b"),
    )
    for op, pat in eng_patterns:
        m = re.search(pat, s, re.I)
        if m:
            return op, _parse_int_literal(m.group(1))

    return None


def _try_parse_direct_keyword(s: str, strings: list[str]) -> Optional[LeafCondition]:
    """Parse direct keyword expressions like `f.out_count_10m >= 1` or `event.memo contains_any [...]`."""
    m = re.match(r"^((?:event|customer|counterparty|merchant|device|geo|tx|account|f)\.[a-zA-Z0-9_]+)\s+(.+)$", s)
    if not m:
        return None

    kw = m.group(1)
    rest = m.group(2).strip()
    spec: Optional[KeywordSpec] = KEYWORD_REGISTRY.get(kw)
    if spec is None:
        raise CompilationError(f"Unknown keyword: {kw!r}")

    # is_missing / is_present
    if re.fullmatch(r"(?:is\s+missing|is\s+not\s+present|is_missing(?:\s+true)?)", rest, re.I):
        return LeafCondition(kw, "is_missing", True)
    if re.fullmatch(r"(?:is\s+not\s+missing|is\s+present|is_missing\s+false)", rest, re.I):
        return LeafCondition(kw, "is_missing", False)

    # contains_any
    m_ca = re.match(r"^(?:contains_any|contains\s+any\s+of|contains)\s+(.+)$", rest, re.I)
    if m_ca:
        if spec.value_type != "str":
            raise CompilationError(f"contains_any requires string keyword, got {kw!r} ({spec.value_type})")
        vals = _parse_value_list(m_ca.group(1), "str", strings)
        if not vals:
            raise CompilationError(f"contains_any requires non-empty string list for {kw!r}")
        return LeafCondition(kw, "contains_any", vals)

    # not_in
    m_nin = re.match(r"^(?:not_in|not\s+in|is\s+not\s+in|is\s+not\s+one\s+of)\s+(.+)$", rest, re.I)
    if m_nin:
        vals = _parse_value_list(m_nin.group(1), spec.value_type, strings)
        return LeafCondition(kw, "not_in", vals)

    # in
    m_in = re.match(r"^(?:in|is\s+in|is\s+one\s+of)\s+(.+)$", rest, re.I)
    if m_in:
        vals = _parse_value_list(m_in.group(1), spec.value_type, strings)
        return LeafCondition(kw, "in", vals)

    # Numeric comparisons for int keywords
    if spec.value_type == "int":
        cmp_res = _parse_numeric_comparison(rest)
        if cmp_res is not None:
            op, val = cmp_res
            return LeafCondition(kw, op, val)  # type: ignore[arg-type]
        raise CompilationError(f"Invalid numeric comparison for {kw!r}: {rest!r}")

    # Equality / inequality for bool and str keywords
    m_neq = re.match(r"^(?:!=|is\s+not|does\s+not\s+equal|equals\s+not)\s+(.+)$", rest, re.I)
    if m_neq:
        val = _parse_typed_literal(m_neq.group(1), spec.value_type, strings)
        return LeafCondition(kw, "neq", val)

    m_eq = re.match(r"^(?:==|=|is|equals)\s+(.+)$", rest, re.I)
    if m_eq:
        val = _parse_typed_literal(m_eq.group(1), spec.value_type, strings)
        return LeafCondition(kw, "eq", val)

    raise CompilationError(f"Unparseable operator/value for keyword {kw!r}: {rest!r}")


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
}


def _parse_str_field_predicate(kw: str, rest: str, strings: list[str]) -> LeafCondition:
    rest = rest.strip()
    if re.fullmatch(r"is\s+missing|is\s+not\s+present", rest, re.I):
        return LeafCondition(kw, "is_missing", True)
    if re.fullmatch(r"is\s+not\s+missing|is\s+present", rest, re.I):
        return LeafCondition(kw, "is_missing", False)

    m_ca = re.match(r"^(?:contains|includes|mentions)(?:\s+any\s+of)?\s+(.+)$", rest, re.I)
    if m_ca:
        vals = _parse_value_list(m_ca.group(1), "str", strings)
        if not vals:
            raise CompilationError(f"Empty contains_any list for {kw!r}")
        return LeafCondition(kw, "contains_any", vals)

    m_nin = re.match(r"^(?:is\s+)?(?:not\s+in|not\s+one\s+of)\s+(.+)$", rest, re.I)
    if m_nin:
        vals = _parse_value_list(m_nin.group(1), "str", strings)
        return LeafCondition(kw, "not_in", vals)

    m_in = re.match(r"^(?:is\s+)?(?:in|one\s+of)\s+(.+)$", rest, re.I)
    if m_in:
        vals = _parse_value_list(m_in.group(1), "str", strings)
        return LeafCondition(kw, "in", vals)

    m_neq = re.match(r"^(?:is\s+not|!=|does\s+not\s+equal)\s+(.+)$", rest, re.I)
    if m_neq:
        val = _parse_typed_literal(m_neq.group(1), "str", strings)
        return LeafCondition(kw, "neq", val)

    m_eq = re.match(r"^(?:is|==|=|equals)\s+(.+)$", rest, re.I)
    if m_eq:
        val = _parse_typed_literal(m_eq.group(1), "str", strings)
        return LeafCondition(kw, "eq", val)

    raise CompilationError(f"Could not parse string predicate for {kw!r}: {rest!r}")


def _extract_window_minutes(s: str) -> Optional[int]:
    m = re.search(r"\bin\s+the\s+(?:last\s+)?(\d+)\s+minutes?(?:\s+before\s+this\s+(?:one|event|transaction|payment))?\b", s, re.I)
    if m:
        return int(m.group(1))
    m2 = re.search(r"\bwithin\s+(?:the\s+last\s+)?(\d+)\s+minutes?\b", s, re.I)
    if m2:
        return int(m2.group(1))
    return None


def _parse_atomic_predicate(s: str, strings: list[str]) -> ConditionNode:
    # 1. Direct keyword reference (e.g. `f.out_count_10m >= 1`)
    direct = _try_parse_direct_keyword(s, strings)
    if direct is not None:
        return direct

    low = s.lower()

    # 2. Compound shorthands (Night 0 & common transfer+counterparty patterns)
    if re.search(
        r"\btransfer\s+to\s+a\s+(?:new\s+)?(?:payee|counterparty)\s+(?:they|this\s+customer|the\s+customer)\s+ha(?:s|ve)\s+never\s+paid\s+before\b",
        low,
    ) or re.search(r"\btransfer\s+to\s+a\s+(?:new|first[- ]time)\s+(?:payee|counterparty)\b", low):
        return AllCondition(
            (
                LeafCondition("event.type", "eq", "TRANSFER"),
                LeafCondition("counterparty.is_new", "eq", True),
            )
        )

    if re.search(r"\btransfer\s+to\s+a\s+confirmed\s+fraud\s+(?:payee|counterparty)\b", low):
        return AllCondition(
            (
                LeafCondition("event.type", "eq", "TRANSFER"),
                LeafCondition("counterparty.confirmed_fraud", "eq", True),
            )
        )

    # 3. Temporal features: mins_since_*
    mins_since_map: tuple[tuple[str, str], ...] = (
        ("f.mins_since_sim_swap", r"\bsim\s+(?:was\s+swapped|swap)\b"),
        ("f.mins_since_password_reset", r"\bpassword\s+(?:was\s+reset|reset)\b"),
        ("f.mins_since_device_change", r"\bdevice\s+(?:was\s+changed|change)\b"),
        ("f.mins_since_beneficiary_add", r"\bbeneficiary\s+(?:was\s+added|add(?:ition)?)\b"),
        ("f.mins_since_last_in", r"\b(?:last\s+incoming\s+(?:credit|payment|transfer)|last\s+money\s+in|received\s+money)\b"),
    )
    for kw, pat in mins_since_map:
        if re.search(pat, low):
            if re.search(r"\bis\s+missing\b|\bno\s+prior\b|\bnever\b", low):
                return LeafCondition(kw, "is_missing", True)
            cmp_res = _parse_numeric_comparison(s)
            if cmp_res is not None:
                return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 4. Temporal features: failed logins
    if re.search(r"\bfailed\s+(?:to\s+log\s*in|logins?)\b", low):
        win = _extract_window_minutes(s)
        kw = f"f.failed_logins_{win}m" if win is not None else None
        if kw not in KEYWORD_REGISTRY:
            raise CompilationError(f"Unsupported failed_logins window ({win}m) in: {s!r}")
        # Strip window phrase before extracting threshold so window number isn't mistaken for threshold
        stripped = re.sub(r"\bin\s+the\s+(?:last\s+)?\d+\s+minutes?(?:\s+before\s+this\s+(?:one|event|transaction|payment))?\b", "", s, flags=re.I)
        cmp_res = _parse_numeric_comparison(stripped)
        if cmp_res is not None:
            return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 5. Temporal features: outgoing payments count / sum
    if re.search(r"\boutgoing\s+(?:payments?|transactions?)\b|\btotal\s+outgoing\b", low):
        win = _extract_window_minutes(s)
        is_sum = bool(re.search(r"\b(?:total|sum|amount|volume|taka|bdt)\b", low))
        kw = (f"f.out_sum_{win}m" if is_sum else f"f.out_count_{win}m") if win is not None else None
        if kw not in KEYWORD_REGISTRY:
            raise CompilationError(f"Unsupported outgoing feature window ({win}m) in: {s!r}")
        stripped = re.sub(r"\bin\s+the\s+(?:last\s+)?\d+\s+minutes?(?:\s+before\s+this\s+(?:one|event|transaction|payment))?\b", "", s, flags=re.I)
        cmp_res = _parse_numeric_comparison(stripped)
        if cmp_res is not None:
            return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 6. Temporal features: incoming credits sum / count
    if re.search(r"\bincoming\s+(?:credits?|payments?|transactions?|amount|volume)\b|\btotal\s+incoming\b", low):
        win = _extract_window_minutes(s)
        is_sum = bool(re.search(r"\b(?:total|sum|amount|volume|taka|bdt)\b", low))
        kw = (f"f.in_sum_{win}m" if is_sum else f"f.in_count_{win}m") if win is not None else None
        if kw not in KEYWORD_REGISTRY:
            raise CompilationError(f"Unsupported incoming feature window ({win}m) in: {s!r}")
        stripped = re.sub(r"\bin\s+the\s+(?:last\s+)?\d+\s+minutes?(?:\s+before\s+this\s+(?:one|event|transaction|payment))?\b", "", s, flags=re.I)
        cmp_res = _parse_numeric_comparison(stripped)
        if cmp_res is not None:
            return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 7. Temporal features: card testing (small card txns, distinct merchants, card count)
    if re.search(r"\bdistinct\s+merchants?\b|\bunique\s+merchants?\b|\bdifferent\s+merchants?\b", low):
        win = _extract_window_minutes(s) or 10
        kw = f"f.card_distinct_merchants_{win}m"
        if kw not in KEYWORD_REGISTRY:
            raise CompilationError(f"Unsupported card_distinct_merchants window ({win}m) in: {s!r}")
        stripped = re.sub(r"\bin\s+the\s+(?:last\s+)?\d+\s+minutes?(?:\s+before\s+this\s+(?:one|event|transaction|payment))?\b", "", s, flags=re.I)
        cmp_res = _parse_numeric_comparison(stripped)
        if cmp_res is not None:
            return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\bsmall\s+card\s+(?:transactions?|payments?)\b", low):
        win = _extract_window_minutes(s) or 10
        kw = f"f.card_small_count_{win}m"
        if kw not in KEYWORD_REGISTRY:
            raise CompilationError(f"Unsupported card_small_count window ({win}m) in: {s!r}")
        stripped = re.sub(r"\bin\s+the\s+(?:last\s+)?\d+\s+minutes?(?:\s+before\s+this\s+(?:one|event|transaction|payment))?\b", "", s, flags=re.I)
        cmp_res = _parse_numeric_comparison(stripped)
        if cmp_res is not None:
            return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\bcard\s+(?:transactions?|payments?)\b", low) and _extract_window_minutes(s) is not None:
        win = _extract_window_minutes(s)
        kw = f"f.card_count_{win}m"
        if kw not in KEYWORD_REGISTRY:
            raise CompilationError(f"Unsupported card_count window ({win}m) in: {s!r}")
        stripped = re.sub(r"\bin\s+the\s+(?:last\s+)?\d+\s+minutes?(?:\s+before\s+this\s+(?:one|event|transaction|payment))?\b", "", s, flags=re.I)
        cmp_res = _parse_numeric_comparison(stripped)
        if cmp_res is not None:
            return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 8. Temporal features: distinct payees / senders / accounts on device
    if re.search(r"\b(?:distinct|unique|different)\s+payees?\b", low):
        win = _extract_window_minutes(s) or 60
        kw = f"f.distinct_payees_{win}m"
        if kw not in KEYWORD_REGISTRY:
            raise CompilationError(f"Unsupported distinct_payees window ({win}m) in: {s!r}")
        stripped = re.sub(r"\bin\s+the\s+(?:last\s+)?\d+\s+minutes?(?:\s+before\s+this\s+(?:one|event|transaction|payment))?\b", "", s, flags=re.I)
        cmp_res = _parse_numeric_comparison(stripped)
        if cmp_res is not None:
            return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\b(?:distinct|unique|different)\s+senders?\b", low):
        win = _extract_window_minutes(s) or 60
        kw = f"f.distinct_senders_to_payee_{win}m"
        if kw not in KEYWORD_REGISTRY:
            raise CompilationError(f"Unsupported distinct_senders_to_payee window ({win}m) in: {s!r}")
        stripped = re.sub(r"\bin\s+the\s+(?:last\s+)?\d+\s+minutes?(?:\s+before\s+this\s+(?:one|event|transaction|payment))?\b", "", s, flags=re.I)
        cmp_res = _parse_numeric_comparison(stripped)
        if cmp_res is not None:
            return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\b(?:distinct|unique|different)\s+(?:accounts?|customers?)\s+on\s+(?:this|the)\s+device\b", low):
        win = _extract_window_minutes(s) or 60
        kw = f"f.distinct_accounts_on_device_{win}m"
        if kw not in KEYWORD_REGISTRY:
            raise CompilationError(f"Unsupported distinct_accounts_on_device window ({win}m) in: {s!r}")
        stripped = re.sub(r"\bin\s+the\s+(?:last\s+)?\d+\s+minutes?(?:\s+before\s+this\s+(?:one|event|transaction|payment))?\b", "", s, flags=re.I)
        cmp_res = _parse_numeric_comparison(stripped)
        if cmp_res is not None:
            return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 9. Temporal features: MFS cash-out count / sum
    if re.search(r"\bmfs\s+cash-?outs?\b", low) and _extract_window_minutes(s) is not None:
        win = _extract_window_minutes(s)
        is_sum = bool(re.search(r"\b(?:total|sum|amount|volume|taka|bdt)\b", low))
        kw = f"f.mfs_sum_{win}m" if is_sum else f"f.mfs_count_{win}m"
        if kw not in KEYWORD_REGISTRY:
            raise CompilationError(f"Unsupported MFS feature window ({win}m) in: {s!r}")
        stripped = re.sub(r"\bin\s+the\s+(?:last\s+)?\d+\s+minutes?(?:\s+before\s+this\s+(?:one|event|transaction|payment))?\b", "", s, flags=re.I)
        cmp_res = _parse_numeric_comparison(stripped)
        if cmp_res is not None:
            return LeafCondition(kw, cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 10. Built-in boolean & numeric facts
    if re.search(r"\b(?:payee|counterparty)\b.*\b(?:never\s+paid\s+before|is\s+new|first[- ]time)\b|\bnew\s+(?:payee|counterparty)\b", low):
        return LeafCondition("counterparty.is_new", "eq", True)
    if re.search(r"\b(?:known|existing)\s+(?:payee|counterparty)\b|\b(?:payee|counterparty)\s+is\s+not\s+new\b", low):
        return LeafCondition("counterparty.is_new", "eq", False)

    if re.search(r"\bconfirmed\s+fraud\b|\bflagged\s+as\s+fraud\b|\bknown\s+fraud\s+(?:payee|counterparty)\b", low):
        val = not bool(re.search(r"\bnot\b", low))
        return LeafCondition("counterparty.confirmed_fraud", "eq", val)

    if re.search(r"\b(?:new|unrecognized|unknown)\s+device\b|\bdevice\s+is\s+new\b", low):
        return LeafCondition("device.is_new", "eq", True)
    if re.search(r"\bknown\s+device\b|\bdevice\s+is\s+not\s+new\b", low):
        return LeafCondition("device.is_new", "eq", False)

    if re.search(r"\b(?:geo|location)\s+(?:mismatch|does\s+not\s+match\s+home|differs?\s+from\s+home|is\s+different\s+from\s+home|is\s+outside\s+home)\b", low):
        return LeafCondition("geo.mismatch", "eq", True)
    if re.search(r"\b(?:geo|location)\s+is\s+(?:the\s+customer'?s\s+)?home\b|\bmatches?\s+home\s+(?:geo|location)\b", low):
        return LeafCondition("geo.is_home", "eq", True)

    if re.search(r"\b(?:at\s+night|during\s+night(?:\s+hours)?|night[- ]?time|is\s+at\s+night)\b", low):
        val = not bool(re.search(r"\bnot\b", low))
        return LeafCondition("tx.is_night", "eq", val)

    if re.search(r"\b(?:foreign|international)\s+merchant\b|\bmerchant\s+is\s+foreign\b", low):
        val = not bool(re.search(r"\bnot\b", low))
        return LeafCondition("merchant.is_foreign", "eq", val)

    if re.search(r"\b(?:dhaka\s+hour|hour\s+of\s+day)\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("tx.hour_dhaka", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\b(?:%|percent)\s+of\s+(?:the\s+)?(?:account\s+)?balance\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("tx.pct_of_balance", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\b(?:times|multiple\s+of)\s+(?:the\s+)?(?:customer'?s\s+)?(?:average|avg)\s+monthly\s+out", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("tx.multiple_of_avg_monthly_out", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\baccount\s+balance\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("account.balance", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 11. Customer numeric fields
    if re.search(r"\b(?:inactive|dormant|last\s+active)\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("customer.last_active_days", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\baccount\s+age\b|\baccount\s+is\s+(?:older|younger|less|more)\s+than\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("customer.account_age_days", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    if re.search(r"\b(?:average|avg)\s+monthly\s+out(?:going)?\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("customer.avg_monthly_out", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 12. Event amount
    if re.search(r"\bamount\b", low):
        cmp_res = _parse_numeric_comparison(s)
        if cmp_res is not None:
            return LeafCondition("event.amount", cmp_res[0], cmp_res[1])  # type: ignore[arg-type]

    # 13. Event memo (contains_any / is_missing / eq)
    m_memo = re.match(r"^(?:the\s+)?(?:event\s+|transfer\s+|transaction\s+)?memo\s+(.+)$", s, re.I)
    if m_memo:
        return _parse_str_field_predicate("event.memo", m_memo.group(1), strings)

    # 14. Event / customer / counterparty / merchant string fields
    str_field_patterns: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("event.rail", re.compile(r"^(?:the\s+)?(?:transfer\s+|payment\s+)?rail\s+(.+)$", re.I)),
        ("event.entry_mode", re.compile(r"^(?:the\s+)?entry\s+mode\s+(.+)$", re.I)),
        ("event.biller_category", re.compile(r"^(?:the\s+)?biller\s+category\s+(.+)$", re.I)),
        ("customer.segment", re.compile(r"^(?:the\s+)?customer(?:'s)?\s+segment\s+(.+)$", re.I)),
        ("customer.age_band", re.compile(r"^(?:the\s+)?customer(?:'s)?\s+age\s+band\s+(.+)$", re.I)),
        ("customer.home_geo", re.compile(r"^(?:the\s+)?customer(?:'s)?\s+home\s+(?:geo|location|city)\s+(.+)$", re.I)),
        ("counterparty.bank", re.compile(r"^(?:the\s+)?(?:payee|counterparty)(?:'s)?\s+bank\s+(.+)$", re.I)),
        ("counterparty.name", re.compile(r"^(?:the\s+)?(?:payee|counterparty)(?:'s)?\s+name\s+(.+)$", re.I)),
        ("merchant.category", re.compile(r"^(?:the\s+)?merchant(?:'s)?\s+category\s+(.+)$", re.I)),
        ("merchant.country", re.compile(r"^(?:the\s+)?merchant(?:'s)?\s+country\s+(.+)$", re.I)),
        ("event.geo", re.compile(r"^(?:the\s+)?(?:event\s+|transaction\s+)?(?:geo|location|city)\s+(.+)$", re.I)),
    )
    for kw, pat in str_field_patterns:
        m_sf = pat.match(s)
        if m_sf:
            return _parse_str_field_predicate(kw, m_sf.group(1), strings)

    # 15. Event type phrasings ("it's a transfer", "it is an MFS cash-out", "this is a card payment")
    m_ev_list = re.match(r"^(?:the\s+)?(?:event|transaction)\s+type\s+(.+)$", s, re.I)
    if m_ev_list:
        return _parse_str_field_predicate("event.type", m_ev_list.group(1), strings)

    m_ev = re.match(
        r"^(?:it'?s|it\s+is|this\s+is|the\s+event\s+is)\s+(?:an?\s+)?(transfer|mfs\s+cash-?out|cash-?out|cashout|card\s+payment|card\s+transaction|card\s+txn|bill\s+payment|bill\s+pay|salary\s+credit|remittance(?:\s+in)?)$",
        low,
    )
    if m_ev:
        canonical = _EVENT_TYPE_MAP[re.sub(r"\s+", " ", m_ev.group(1).strip())]
        return LeafCondition("event.type", "eq", canonical)

    # 16. Online / POS shorthand for entry_mode
    if re.fullmatch(r"(?:it'?s|it\s+is|this\s+is)?\s*(?:an?\s+)?online\s+card\s+(?:transaction|payment)", low):
        return AllCondition(
            (
                LeafCondition("event.type", "eq", "CARD_TXN"),
                LeafCondition("event.entry_mode", "eq", "ONLINE"),
            )
        )

    # 17. Customer segment shorthand ("the customer is elderly" / "the customer is a student")
    m_seg = re.match(
        r"^(?:the\s+)?customer\s+is\s+(?:an?\s+)?(student|salaried|business|elderly|expat_family|general)(?:\s+customer)?$",
        low,
    )
    if m_seg:
        return LeafCondition("customer.segment", "eq", m_seg.group(1).upper())

    raise CompilationError(f"Unparseable condition clause: {s!r}")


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
