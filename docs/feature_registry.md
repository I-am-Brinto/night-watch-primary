# Night Watch — Feature & Built-In Fact Registry

Synced with official `Night_Watch_Rule_Language.pdf` (§1.5, §1.6, §2 pp. 5–6, 10–15).

## Overview

The Night Watch feature layer computes deterministic facts for every money event that reaches the rule engine. It is split into three modules with a strict one-directional dependency on `app/state/models.py` and `app/rules/ast_schema.py`:

| Module | Responsibility |
|---|---|
| `app/features/keyword_registry.py` | **Single source of truth** (`KeywordSpec` table: 36 `event.*` fields, 8 built-in facts, 49 `f.*` temporal features) shared by the Rule Compiler and Feature Engine. |
| `app/features/builtins.py` | Dynamic `event.<path>` field extraction (no coercion; empty string `""` is present; non-dict/array intermediates return `None`) and all 8 official built-in derived facts. |
| `app/features/feature_engine.py` | Session history indexer (`record_event_in_history`), metadata-driven temporal feature engine (`compute_feature`), and rule-scoped fact builder (`build_required_facts`). |

## Core Guarantees

1. **Zero Floating-Point Arithmetic**: All monetary sums (`sum_amount`), monthly average percentages (`txn.amount_pct_of_monthly_avg = (amount * 100) // max(1, avg_monthly_out)`), calendar day differences (`counterparty.first_seen_days`), and elapsed minutes (`(delta.days * 86400 + delta.seconds) // 60`) use exact Python integer arithmetic.
2. **Exact Inclusive Window Boundaries**: For a feature with `window_minutes = W` evaluated at event timestamp `t`, qualifying events with `ts` in `[t - W, t]` (inclusive on both ends) are included. Events at `t - W - 1s` or `t + 1s` are excluded.
3. **Missing Grouping Key Rule (§1.6 item 3)**: If the current event has no value at a feature's `grouping_key` (`account`, `customer`, `card`, `device`, `payee`), `compute_feature` returns `None` (missing) — even if `empty_behavior == "zero"`. Past events missing that key never count.
4. **Explicit `include_current` Semantics**: Controlled strictly by `KeywordSpec.include_current` (never inferred from keyword names). Six features set `include_current = True`: `f.agents_90m`, `f.card_max_120m`, `f.cp_senders_30m`, `f.out_sum_30m_inc`, `f.senders_15m`, `f.senders_to_cp_60m`.
5. **Type-Aware Distinct & Strict Latest Field**:
   - `distinct` keys values as `(type(v), v)` so values of different JSON/Python types (e.g. `1`, `True`, `"1"`) are distinct, skipping `None`.
   - `latest_field` inspects ONLY the single latest qualifying event (ties broken by highest `seq`) and returns `extract_event_field(target_field, latest)` — returning `None` if that latest event lacks the field (never falling back to older events).
6. **Strict Echo Filtering (`response.facts`)**:
   - `build_required_facts(event, session_state, active_ruleset)` iterates over `active_ruleset.enabled_referenced_facts()` in deterministic order.
   - `echo_facts` contains **only** keywords with `echo_in_facts == True` (built-ins and `f.*` features referenced by enabled rules). `event.*` fields and disabled rules' facts are **never** included.

## History Recording (`record_event_in_history`)

Committed events are appended to `session_state.history`, stored in `processed_events_by_seq[event.seq]`, and indexed strictly by their own keys:
- `events_by_customer` (`event.customer_id`)
- `events_by_account` (`event.account_id` only — no receiver dual-indexing for `INTERNAL` transfers)
- `events_by_device` (`event.device_id` only)
- `events_by_card` (`event.card_id`)
- `events_by_payee` (`event.counterparty.account_id`)
- `events_by_agent` (`event.agent_id`)

## 1. Event Fields (36 Official `event.<path>` Keywords, `echo_in_facts = False`)

Extracted dynamically by walking `keyword.removeprefix("event.").split(".")` on `CanonicalEvent.raw_payload`:

`event.type`, `event.amount`, `event.account_id`, `event.customer.id`, `event.customer.segment`, `event.customer.age_band`, `event.customer.account_age_days`, `event.customer.last_active_days`, `event.customer.avg_monthly_out`, `event.customer.home_geo`, `event.geo`, `event.device_id`, `event.rail`, `event.memo`, `event.counterparty.account_id`, `event.counterparty.bank`, `event.counterparty.name`, `event.counterparty.first_seen`, `event.agent_id`, `event.card_id`, `event.merchant.id`, `event.merchant.category`, `event.merchant.country`, `event.entry_mode`, `event.biller_category`, `event.source`, `event.source_country`, `event.success`, `event.old_device_id`, `event.new_device_id`, `event.method`, `event.beneficiary.account_id`, `event.beneficiary.bank`, `event.beneficiary.name`, `event.ref_seq`, `event.verdict`.

## 2. Built-In Derived Facts (8 Official Keywords, `echo_in_facts = True`)

| Keyword | Type | Scope | Definition |
|---|---|---|---|
| `account.balance` | `int` | Money-out only | `session_state.accounts[event.account_id].available_balance` |
| `txn.hour` | `int` | Money-out only | Dhaka clock hour `0..23` (`event.ts.astimezone(UTC+06:00).hour`) |
| `txn.geo_is_home` | `bool` | `TRANSFER`, `MFS_CASHOUT` | Exact case-sensitive `event.geo == event.customer.home_geo` (`None` on `CARD_TXN`, `BILL_PAY`, or missing `geo`/`home_geo`) |
| `txn.amount_pct_of_monthly_avg` | `int` | Money-out only | `(amount * 100) // max(1, avg_monthly_out)` |
| `counterparty.is_new` | `bool` | `TRANSFER` only | `counterparty.get("first_seen") is None` |
| `counterparty.first_seen_days` | `int` | `TRANSFER` only | `(event_dhaka_date - date.fromisoformat(first_seen)).days` (`None` if `first_seen` is null) |
| `counterparty.confirmed_fraud` | `bool` | `TRANSFER` only | `counterparty.account_id in session_state.confirmed_fraud_payees` |
| `counterparty.mins_since_beneficiary_add` | `int` | `TRANSFER` only | Full minutes rounded down since this customer's latest `BENEFICIARY_ADD` for `counterparty.account_id` (`None` if never) |

## 3. Temporal Features (49 Official `f.*` Keywords, `echo_in_facts = True`)

| Keyword | Source Events | Group | Window | Filter | Aggregation | Target | Incl. Current | Empty |
|---|---|---|---|---|---|---|---|---|
| `f.agents_90m` | `MFS_CASHOUT` | `account` | 90m | — | `distinct` | `event.agent_id` | Yes | `0` |
| `f.bills_20m` | `BILL_PAY` | `account` | 20m | — | `count` | — | No | `0` |
| `f.card_30m` | `CARD_TXN` | `card` | 30m | — | `count` | — | No | `0` |
| `f.card_cnt_5m` | `CARD_TXN` | `card` | 5m | — | `count` | — | No | `0` |
| `f.card_count_10m` | `CARD_TXN` | `card` | 10m | — | `count` | — | No | `0` |
| `f.card_max_120m` | `CARD_TXN` | `card` | 120m | — | `max_amount` | — | Yes | `None` |
| `f.card_max_30m` | `CARD_TXN` | `card` | 30m | — | `max_amount` | — | No | `None` |
| `f.card_txn_15m` | `CARD_TXN` | `card` | 15m | — | `count` | — | No | `0` |
| `f.cash_count_60m` | `MFS_CASHOUT` | `customer` | 60m | — | `count` | — | No | `0` |
| `f.cash_max_45m` | `MFS_CASHOUT` | `account` | 45m | — | `max_amount` | — | No | `None` |
| `f.cashouts_10m` | `MFS_CASHOUT` | `account` | 10m | — | `count` | — | No | `0` |
| `f.cp_senders_30m` | `TRANSFER` | `payee` | 30m | — | `distinct` | `event.account_id` | Yes | `0` |
| `f.cust_amt_60m` | `TRANSFER`, `LOGIN` | `customer` | 60m | — | `sum_amount` | — | No | `0` |
| `f.dev_big_60m` | `TRANSFER`, `MFS_CASHOUT` | `device` | 60m | `amount_gte_10000` | `count` | — | No | `0` |
| `f.dev_fail_30m` | `LOGIN` | `device` | 30m | `login_failed` | `count` | — | No | `0` |
| `f.dev_people_60m` | `LOGIN`, `TRANSFER` | `device` | 60m | — | `distinct` | `event.customer.id` | No | `0` |
| `f.devices_60m` | `LOGIN` | `customer` | 60m | — | `distinct` | `event.device_id` | No | `0` |
| `f.failed_25m` | `LOGIN` | `customer` | 25m | `login_failed` | `count` | — | No | `0` |
| `f.failed_logins_{20,30,45,60}m` | `LOGIN` | `customer` | 20/30/45/60m | `login_failed` | `count` | — | No | `0` |
| `f.last_memo` | `TRANSFER` | `account` | — | — | `latest_field` | `event.memo` | No | `None` |
| `f.last_out_memo` | `TRANSFER`, `MFS_CASHOUT` | `account` | — | — | `latest_field` | `event.memo` | No | `None` |
| `f.last_reset_method` | `PASSWORD_RESET` | `customer` | — | — | `latest_field` | `event.method` | No | `None` |
| `f.mins_since_device_change` | `DEVICE_CHANGE` | `customer` | — | — | `mins_since_latest` | — | No | `None` |
| `f.mins_since_fail` | `LOGIN` | `customer` | — | `login_failed` | `mins_since_latest` | — | No | `None` |
| `f.mins_since_login` | `LOGIN` | `customer` | — | `login_success` | `mins_since_latest` | — | No | `None` |
| `f.mins_since_out` | `MONEY_OUT` | `account` | — | — | `mins_since_latest` | — | No | `None` |
| `f.mins_since_reset` | `PASSWORD_RESET` | `customer` | — | — | `mins_since_latest` | — | No | `None` |
| `f.mins_since_sim_swap` | `SIM_SWAP` | `customer` | — | — | `mins_since_latest` | — | No | `None` |
| `f.new_device` | `DEVICE_CHANGE` | `customer` | — | — | `latest_field` | `event.new_device_id` | No | `None` |
| `f.out_cnt_60m` | `MONEY_OUT` | `account` | 60m | — | `count` | — | No | `0` |
| `f.out_count_{10,15,20,25,30}m` | `MONEY_OUT` | `account` | 10/15/20/25/30m | — | `count` | — | No | `0` |
| `f.out_new_sum_90m` | `TRANSFER` | `account` | 90m | `counterparty_first_seen_null` | `sum_amount` | — | No | `0` |
| `f.out_sum_30m_inc` | `MONEY_OUT` | `account` | 30m | — | `sum_amount` | — | Yes | `0` |
| `f.out_sum_{15,30,60,90}m` | `MONEY_OUT` | `account` | 15/30/60/90m | — | `sum_amount` | — | No | `0` |
| `f.payers_60m` | `TRANSFER` | `payee` | 60m | — | `distinct` | `event.account_id` | No | `0` |
| `f.senders_15m` | `TRANSFER` | `payee` | 15m | — | `distinct` | `event.account_id` | Yes | `0` |
| `f.senders_to_cp_60m` | `TRANSFER` | `payee` | 60m | — | `distinct` | `event.account_id` | Yes | `0` |
| `f.small_card_10m` | `CARD_TXN` | `card` | 10m | `amount_lte_100` | `count` | — | No | `0` |
| `f.tr_max_60m` | `TRANSFER` | `account` | 60m | — | `max_amount` | — | No | `None` |

### Named Filters
- `login_failed`: `raw_payload.get("success") is False`
- `login_success`: `raw_payload.get("success") is True`
- `amount_gte_10000`: strict `int` (not `bool`) `amount >= 10000`
- `amount_lte_100`: strict `int` (not `bool`) `amount <= 100`
- `counterparty_first_seen_null`: `isinstance(counterparty, dict) and counterparty.get("first_seen") is None`
