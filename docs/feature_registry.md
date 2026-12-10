# Night Watch — Feature & Built-In Fact Registry

## Overview

The Night Watch feature layer computes deterministic facts for every money event that reaches the rule engine. It is split into three modules with a strict one-directional dependency on `app/state/models.py` and `app/rules/ast_schema.py`:

| Module | Responsibility |
|---|---|
| `app/features/keyword_registry.py` | **Single source of truth** (`KeywordSpec` table) shared by the Rule Compiler and Feature Engine. |
| `app/features/builtins.py` | Direct `event.*` / `customer.*` / `counterparty.*` / `merchant.*` field extraction (no coercion) and all 11 built-in derived facts. |
| `app/features/feature_engine.py` | Session history indexer (`record_event_in_history`), metadata-driven temporal feature engine (`compute_feature`), and rule-scoped fact builder (`build_required_facts`). |

## Core Guarantees

1. **Zero Floating-Point Arithmetic**: All monetary sums (`sum_amount`), balance ratios (`tx.pct_of_balance = (amount * 100) // available_balance`), monthly multiples (`tx.multiple_of_avg_monthly_out = amount // avg_monthly_out`), and elapsed minutes (`(delta.days * 86400 + delta.seconds) // 60`) use exact Python integer arithmetic.
2. **Exact Inclusive Window Boundaries**: For a feature with `window_minutes = W` evaluated at event timestamp `t`, historical events with `hist.ts` in `[t - W, t]` (inclusive on both ends) are included. Events at `t - W - 1s` or `t + 1s` are excluded.
3. **Explicit `include_current` Semantics**: Whether the current event participates in an aggregation is controlled strictly by `KeywordSpec.include_current` (never inferred from keyword names). All currently registered `f.*` features use `include_current = False`.
4. **Strict Echo Filtering (`response.facts`)**:
   - `build_required_facts(event, session_state, active_ruleset)` iterates over `active_ruleset.enabled_referenced_facts()` in deterministic order.
   - `all_values` contains every keyword referenced by enabled rules (`event.*`, built-ins, `f.*`, and `None` for unknown keywords).
   - `echo_facts` contains **only** keywords with `echo_in_facts == True` (built-ins and `f.*` features referenced by enabled rules). `event.*` fields and disabled rules' facts are **never** included in `echo_facts`.
   - Insertion order matches `enabled_referenced_facts()`, producing exact Night 0 output (`f.mins_since_sim_swap`, `counterparty.is_new`, `f.out_count_10m`, `f.failed_logins_45m`).

## History Recording & Acceleration Indexes (`record_event_in_history`)

When a valid event commits, `record_event_in_history(session_state, event, decision, reason_codes)` appends a `HistoryEntry` to `session_state.history`, stores `processed_events_by_seq[event.seq]`, and updates:

- **Lookup indexes**: `events_by_customer`, `events_by_account`, `events_by_device` (including `DEVICE_CHANGE.new_device_id`), `events_by_card`, `events_by_payee`, `events_by_agent`.
- **INTERNAL transfer dual-indexing**: An `INTERNAL` `TRANSFER` whose `counterparty.account_id` belongs to `session_state.accounts` is indexed in `events_by_account` under both sender and receiver. Non-incoming account features enforce `entry.event.account_id == current_event.account_id` so received internal transfers are never miscounted as outgoing payments.
- **Known devices (`known_devices_by_customer`)**: Updated on successful `LOGIN` (`success is True`), `DEVICE_CHANGE` (`old_device_id`, `new_device_id`, `device_id`), and money events with `device_id`. Failed logins do **not** mark a device as known.
- **Known payees & beneficiaries**: `known_payees_by_customer` records `counterparty.account_id` on `TRANSFER` when `decision in ("APPROVE", "HOLD")` (declined transfers do **not** mark a payee as known). `beneficiaries_by_customer` records added payees on `BENEFICIARY_ADD`.

## 1. Event Fields (`echo_in_facts = False`)

Extracted directly from `CanonicalEvent.raw_payload` without type coercion (`None` if absent or parent object is missing):

- **Event**: `event.type`, `event.amount`, `event.rail`, `event.device_id`, `event.geo`, `event.memo`, `event.agent_id`, `event.card_id`, `event.entry_mode`, `event.biller_category`, `event.account_id`
- **Customer**: `customer.id`, `customer.segment`, `customer.age_band`, `customer.account_age_days`, `customer.last_active_days`, `customer.avg_monthly_out`, `customer.home_geo`
- **Counterparty**: `counterparty.account_id`, `counterparty.bank`, `counterparty.name`, `counterparty.first_seen`
- **Merchant**: `merchant.id`, `merchant.category`, `merchant.country`

## 2. Built-In Derived Facts (`echo_in_facts = True`)

| Keyword | Type | Definition | Missing (`None`) Condition |
|---|---|---|---|
| `counterparty.is_new` | `bool` | `True` iff `counterparty.first_seen is None` and `counterparty.account_id` not in `known_payees_by_customer[customer_id]` | No `counterparty` object |
| `counterparty.confirmed_fraud` | `bool` | `counterparty.account_id in session_state.confirmed_fraud_payees` | No `counterparty` or `account_id` |
| `device.is_new` | `bool` | `device_id not in known_devices_by_customer[customer_id]` | No `device_id` or `customer_id` |
| `geo.is_home` | `bool` | Exact case-sensitive `event.geo == customer.home_geo` | Missing `geo` or `home_geo` |
| `geo.mismatch` | `bool` | Exact case-sensitive `event.geo != customer.home_geo` | Missing `geo` or `home_geo` |
| `tx.hour_dhaka` | `int` | `event.ts` converted to `UTC+06:00` `.hour` (`0..23`) | Never `None` |
| `tx.is_night` | `bool` | `config.night_start <= event.ts <= config.night_end` | Never `None` |
| `account.balance` | `int` | `session_state.accounts[event.account_id].available_balance` | Unknown or missing `account_id` |
| `tx.pct_of_balance` | `int` | `(amount * 100) // available_balance` | Missing `amount` or `available_balance <= 0` |
| `tx.multiple_of_avg_monthly_out` | `int` | `amount // customer.avg_monthly_out` | Missing `amount` or `avg_monthly_out <= 0` |
| `merchant.is_foreign` | `bool` | `merchant.country != "BD"` | Missing `merchant` or `country` |

## 3. Temporal Features (`f.*`, `echo_in_facts = True`)

| Keyword | Source Event Types | Grouping | Window (min) | Filter | Aggregation | Empty |
|---|---|---|---|---|---|---|
| `f.mins_since_sim_swap` | `SIM_SWAP` | `customer` | — | — | `mins_since_latest` | `missing` |
| `f.out_count_10m` | `MONEY_OUT` | `account` | 10 | — | `count` | `zero` |
| `f.failed_logins_45m` | `LOGIN` | `customer` | 45 | `login_failed` | `count` | `zero` |
| `f.mins_since_password_reset` | `PASSWORD_RESET` | `customer` | — | — | `mins_since_latest` | `missing` |
| `f.mins_since_device_change` | `DEVICE_CHANGE` | `customer` | — | — | `mins_since_latest` | `missing` |
| `f.mins_since_beneficiary_add` | `BENEFICIARY_ADD` | `customer` | — | — | `mins_since_latest` | `missing` |
| `f.mins_since_last_in` | `MONEY_IN` + `TRANSFER` | `account` | — | `incoming_credit_to_account` | `mins_since_latest` | `missing` |
| `f.failed_logins_15m` | `LOGIN` | `customer` | 15 | `login_failed` | `count` | `zero` |
| `f.failed_logins_60m` | `LOGIN` | `customer` | 60 | `login_failed` | `count` | `zero` |
| `f.out_count_30m` | `MONEY_OUT` | `account` | 30 | — | `count` | `zero` |
| `f.out_count_60m` | `MONEY_OUT` | `account` | 60 | — | `count` | `zero` |
| `f.out_sum_10m` | `MONEY_OUT` | `account` | 10 | — | `sum_amount` | `zero` |
| `f.out_sum_60m` | `MONEY_OUT` | `account` | 60 | — | `sum_amount` | `zero` |
| `f.in_sum_30m` | `MONEY_IN` + `TRANSFER` | `account` | 30 | `incoming_credit_to_account` | `sum_amount` | `zero` |
| `f.in_sum_60m` | `MONEY_IN` + `TRANSFER` | `account` | 60 | `incoming_credit_to_account` | `sum_amount` | `zero` |
| `f.in_count_30m` | `MONEY_IN` + `TRANSFER` | `account` | 30 | `incoming_credit_to_account` | `count` | `zero` |
| `f.card_count_10m` | `CARD_TXN` | `card` | 10 | — | `count` | `zero` |
| `f.card_small_count_10m` | `CARD_TXN` | `card` | 10 | `small_card_txn` | `count` | `zero` |
| `f.card_distinct_merchants_10m` | `CARD_TXN` | `card` | 10 | — | `distinct_merchants` | `zero` |
| `f.distinct_payees_60m` | `TRANSFER` | `account` | 60 | — | `distinct_payees` | `zero` |
| `f.distinct_senders_to_payee_60m` | `TRANSFER` | `payee` | 60 | — | `distinct_customers` | `zero` |
| `f.distinct_accounts_on_device_60m` | `LOGIN`, `TRANSFER`, `DEVICE_CHANGE`, `PASSWORD_RESET` | `device` | 60 | — | `distinct_customers` | `zero` |
| `f.mfs_count_30m` | `MFS_CASHOUT` | `account` | 30 | — | `count` | `zero` |
| `f.mfs_sum_60m` | `MFS_CASHOUT` | `account` | 60 | — | `sum_amount` | `zero` |

### Named Filters
- `login_failed`: `raw_payload.get("success") is False`
- `small_card_txn`: `event.amount is not None and event.amount <= 500`
- `incoming_credit_to_account`: `SALARY_CREDIT` or `REMITTANCE_IN` for `current_event.account_id`, OR `TRANSFER` with `rail == "INTERNAL"`, `counterparty.account_id == current_event.account_id`, and `entry.decision == "APPROVE"`.
