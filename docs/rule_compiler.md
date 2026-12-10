# Night Watch — Rule Compiler, AST Evaluator & Policy

## Overview

The rule subsystem compiles constrained-English fraud rules into deterministic, immutable ASTs (`CompiledRuleset`), evaluates enabled rules against computed facts with strict JSON typing, and combines multi-rule outcomes via an isolated policy module.

- **Compiler:** `app/rules/compiler.py` (`compile_ruleset`)
- **Evaluator:** `app/rules/evaluator.py` (`evaluate_rules`, `eval_condition`)
- **Combination Policy:** `app/rules/policy.py` (`combine_matched_outcomes`)
- **Canonical AST Schema:** `app/rules/ast_schema.py` (shared)
- **Canonical Keyword Registry:** `app/features/keyword_registry.py` (single source of truth)

---

## Rule Structure & Grammar

### 1. Ruleset Schema Validation
`compile_ruleset(raw_ruleset)` validates:
- `version`: non-empty `str`
- `default`: object with `decision` in `{APPROVE, HOLD, DECLINE}` and `reason` in `VALID_RULE_REASONS`
- `rules`: list of rule objects, each with unique non-empty `id` (`str`), strict `int` `priority` (never `bool`), `bool` `enabled`, and non-empty `str` `text`
- Compiled rules are sorted deterministically by `(priority ascending, id code-point ascending)`.
- Single-rule parses are cached via `@lru_cache(maxsize=2048)` keyed on rule `text`.
- Any structural or parsing failure raises `CompilationError` (HTTP `422 COMPILATION_FAILED`).

### 2. Sentence Structures
Both condition-first and outcome-first phrasings are supported:
- **Condition-first:** `If/When <condition>, [then] <outcome>[, <stop directive>].`
- **Outcome-first:** `<outcome> when/if <condition>. [<stop directive>.]`

### 3. Outcomes, Freeze & Stop Directives
- **Decisions:** `DECLINE` (`decline`, `reject`, `block`), `HOLD` (`hold`, `flag`, `review`, `escalate`, `queue`), `APPROVE` (`approve`, `allow`, `permit`).
- **Reasons:** All canonical enum values and spoken variants for `ACCOUNT_TAKEOVER`, `MULE_ACTIVITY`, `SOCIAL_ENGINEERING_SCAM`, `CARD_TESTING`, `DORMANT_REACTIVATION`, and `NONE`.
- **Freeze:** `freeze the account`, `freeze this account`, `freeze it`, `account freeze`, `freeze=true` (unless negated).
- **Stop Flag (mandatory):**
  - `stop=True`: `don't check any further rules`, `stop checking`, `stop here`, `no further rules`, `short-circuit`, `stop=true`
  - `stop=False`: `keep checking`, `continue checking`, `check the rest`, `don't stop`, `stop=false`

### 4. Boolean Combinators & Predicates
- **Quoted string masking:** Double-quoted (`"..."`) and standalone single-quoted (`'...'`) literals are masked before structural splitting, preserving exact case, punctuation, and Bangla/Unicode text while avoiding interference with contractions (`customer's`, `it's`, `don't`).
- **Combinators:** `AllCondition` (`and`, `all of the following:`, `three things come together:`), `AnyCondition` (`or`, `either ... or ...`, `any of the following:`), `NotCondition` (`not (...)`, `it is not the case that ...`), and `neither A nor B`.
- **AST Depth Limit:** Enforced `ast_depth(condition) <= MAX_AST_DEPTH` (10).
- **Predicates:** Supports both direct keyword syntax (e.g., `f.out_count_10m >= 1`, `event.rail in ["NPSB", "RTGS"]`, `f.mins_since_sim_swap is missing`) and constrained-English phrasings across all keywords in `app/features/keyword_registry.py` (including all Night 0 R-1 and R-2 rules).

---

## AST Operators & Strict JSON Typing (`app/rules/evaluator.py`)

| Operator | Types | Behavior |
|---|---|---|
| `is_missing` | any | `True` if key absent or value is `None` (inverted when `value is False`) |
| `eq` | `int`, `str`, `bool` | Exact same-type equality; strings are case-sensitive |
| `neq` | `int`, `str`, `bool` | Same-type inequality; missing/`None`/type mismatch -> `False` |
| `gt`, `gte`, `lt`, `lte` | strict `int` only | `bool` is never `int`; missing/`None`/type mismatch -> `False` |
| `in`, `not_in` | list/tuple of strict typed values | Strict per-element type check; missing/`None`/type mismatch -> `False` |
| `contains_any` | `str` vs list/tuple of `str` | Unicode NFC normalization + `.lower()` on both sides |

---

## Multi-Rule Combination Policy (`app/rules/policy.py`)

Isolated in `combine_matched_outcomes(matched: list[CompiledRule])`:
1. **Decision precedence:** `DECLINE > HOLD > APPROVE`.
2. **Reason codes:** Evaluation order, deduplicated preserving first-seen order; `"NONE"` is excluded whenever any non-`"NONE"` reason is present, otherwise `["NONE"]`.
3. **Freeze:** `True` iff final decision is `"DECLINE"` and at least one matched rule with `outcome.decision == "DECLINE"` has `outcome.freeze == True` (Problem Statement §10.2 step 6).

---

## Verification Results

Executed `.venv/bin/python -m pytest tests/rules/test_compiler_and_evaluator.py -v`:
- **32 passed, 0 failed** (0.08s)
- Verified Night 0 fixture R-1 and R-2 compilation, identical canonical ASTs for both R-ATO-02 phrasings, exact `referenced_facts` ordering matching Night 0 seq 6 echoed facts, all 5 fraud families + `NONE`, Bangla/Unicode NFC `contains_any`, strict JSON typing, multi-rule policy, and `422 COMPILATION_FAILED` error cases.
