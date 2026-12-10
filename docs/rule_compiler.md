# Night Watch — Rule Compiler, AST Evaluator & Policy

## Overview

The rule subsystem compiles constrained-English fraud rules into deterministic, immutable ASTs (`CompiledRuleset`), evaluates enabled rules against computed facts with strict JSON typing, and combines multi-rule outcomes via an isolated policy module — 100% synced with `Night_Watch_Rule_Language.pdf` (§1.3–§1.7, §2).

- **Compiler:** `app/rules/compiler.py` (`compile_ruleset`)
- **Evaluator:** `app/rules/evaluator.py` (`evaluate_rules`, `eval_condition`)
- **Combination Policy:** `app/rules/policy.py` (`combine_matched_outcomes`)
- **Canonical AST Schema:** `app/rules/ast_schema.py` (shared)
- **Canonical Keyword Registry:** `app/features/keyword_registry.py` (single source of truth: 36 `event.*` fields, 8 built-in facts, 49 `f.*` temporal features)

---

## Rule Structure & Grammar

### 1. Ruleset Schema Validation
`compile_ruleset(raw_ruleset)` validates:
- `version`: non-empty `str`
- `default`: object with `decision` in `{APPROVE, HOLD, DECLINE}` and `reason` in `VALID_RULE_REASONS`
- `rules`: list of rule objects, each with unique non-empty `id` (`str`), strict `int` `priority` (never `bool`), `bool` `enabled`, and non-empty `str` `text`
- Compiled rules are sorted deterministically by `(priority ascending, id code-point ascending)`.
- Single-rule parses are cached via `@lru_cache(maxsize=2048)` keyed on rule `text`.
- Structural errors, missing/conflicting stop directives, missing/ambiguous decisions or reasons, unparseable gibberish, or AST depth > `MAX_AST_DEPTH` (10) raise `CompilationError` (HTTP `422 COMPILATION_FAILED`).

### 2. Undefined Concepts & Unsupported Windows (§1.4 p. 4, §1.6 item 5 p. 6)
Per the Rule Language specification, a rule may intentionally reference a concept or time window not defined in the keyword table (e.g., `"the risk score is 80 or more"`, `"outgoing payments in the 45 minutes before this one"`, or `f.unknown_feature_99m >= 1`).
- Such predicates do **not** raise `CompilationError` (422).
- Instead, they compile to `LeafCondition(fact="unknown.<slug>", op=..., value=...)`, which is absent from `KEYWORD_REGISTRY` and evaluates as **missing (`None`)** at runtime (`False` for all operators except `is_missing` and under `not`).

### 3. Official Keyword Coverage (§1.5 & §2)
- **36 `event.*` fields:** All event fields use the official `event.` prefix (`event.customer.segment`, `event.customer.last_active_days`, `event.merchant.country`, `event.counterparty.bank`, `event.beneficiary.account_id`, etc.).
- **8 built-in facts:** `account.balance`, `txn.hour`, `txn.geo_is_home`, `txn.amount_pct_of_monthly_avg`, `counterparty.is_new`, `counterparty.first_seen_days`, `counterparty.confirmed_fraud`, `counterparty.mins_since_beneficiary_add`.
- **49 `f.*` temporal features:** Exact §2 window/name mapping including `f.out_count_{10,15,20,25,30}m`, `f.out_cnt_60m`, `f.out_sum_{15,30,60,90}m`, `f.out_sum_30m_inc`, `f.out_new_sum_90m`, `f.failed_25m`, `f.failed_logins_{20,30,45,60}m`, `f.dev_fail_30m`, `f.card_cnt_5m`, `f.card_count_10m`, `f.card_txn_15m`, `f.card_30m`, `f.small_card_10m`, `f.card_max_{30,120}m`, `f.bills_20m`, `f.cashouts_10m`, `f.cash_count_60m`, `f.cash_max_45m`, `f.agents_90m`, `f.senders_15m`, `f.cp_senders_30m`, `f.payers_60m`, `f.senders_to_cp_60m`, `f.cust_amt_60m`, `f.dev_big_60m`, `f.dev_people_60m`, `f.devices_60m`, `f.tr_max_60m`, `f.last_memo`, `f.last_out_memo`, `f.last_reset_method`, `f.new_device`, and `f.mins_since_{device_change,fail,login,out,reset,sim_swap}`.

### 4. Spoken Conventions (§1.7)
- **Night 0 canonical ASTs (p. 8):** `"it's a transfer to a payee they have never paid before"` compiles directly to `LeafCondition("counterparty.is_new", "eq", True)` (no redundant `event.type` leaf).
- **Explicit typed literals (intentional type mismatches):** `"the number 1"` -> `int(1)`, `"the string \"7000\""` -> `str("7000")`, `"the boolean true"` -> `bool(True)`.
- **Empty groups & lists:** `"all of an empty list of conditions..."` -> `AllCondition(())`, `"any of an empty list of conditions..."` -> `AnyCondition(())`, `"is one of an empty list of values..."` -> `in []`, `"is none of an empty list of values..."` -> `not_in []`.
- **Negation & operators:** `"it is not the case that ..."` -> `NotCondition(...)`; `"is not equal to"` / `"is something other than"` -> `neq`; `"is missing or null"` -> `is_missing`; `"is one of these: ..."` / `"is none of these: ..."` -> `in` / `not_in`; `"contains any of these, ignoring case: ..."` -> `contains_any`.

---

## AST Operators & Strict JSON Typing (`app/rules/evaluator.py`, §1.4)

| Operator | Types | Behavior |
|---|---|---|
| `is_missing` | any | `value` is **ignored**; returns `True` iff key is absent or value is `None` |
| `eq` | `int`, `str`, `bool` | Exact same-type equality (`bool` is never `int`); strings are case-sensitive |
| `neq` | `int`, `str`, `bool` | Same-type inequality; missing/`None`/type mismatch -> `False` |
| `gt`, `gte`, `lt`, `lte` | strict `int` only | `bool` is never `int`; missing/`None`/type mismatch -> `False` |
| `in` | list/tuple | Missing/`None` -> `False`; empty `[]` -> `False`; element of a different type never equals the fact |
| `not_in` | list/tuple | Missing/`None` -> `False`; empty `[]` -> `True` (when fact present); `not any(_strict_equal(fact, elem))` across mixed-type arrays |
| `contains_any` | `str` vs list/tuple of `str` | Unicode NFC + `.lower()` on both sides; empty `[]` -> `False`; `""` matches any present string |

---

## Multi-Rule Combination Policy (`app/rules/policy.py`)

Isolated in `combine_matched_outcomes(matched: list[CompiledRule])`:
1. **Decision precedence:** `DECLINE > HOLD > APPROVE`.
2. **Reason codes:** Evaluation order, deduplicated preserving first-seen order; `"NONE"` is excluded whenever any non-`"NONE"` reason is present, otherwise `["NONE"]`.
3. **Freeze:** `True` iff final decision is `"DECLINE"` and at least one matched rule with `outcome.decision == "DECLINE"` has `outcome.freeze == True` (Problem Statement §10.2 step 6).

---

## Verification Results

Executed `.venv/bin/pytest tests/rules/test_compiler_and_evaluator.py -v`:
- **36 passed, 0 failed** (0.24s)
- Verified Night 0 R-1 & R-2 exact p. 8 ASTs, §1.4 `is_missing` / `in` / `not_in` / `contains_any` edge cases, §1.7 spoken conventions & typed mismatches, unknown concepts / unsupported windows compiling to missing facts (not 422), all 8 built-in facts, official `event.*` fields, 33+ temporal `f.*` feature mappings, multi-rule policy, and `422 COMPILATION_FAILED` negative tests.
