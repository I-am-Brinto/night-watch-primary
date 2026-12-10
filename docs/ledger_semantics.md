# Night Watch — Banking Ledger & Consequence Semantics

This document specifies the banking ledger, analyst verdict resolution, and 7-step money decision pipeline implemented in `app/banking/` per Problem Statement §10.1–10.5.

## 1. Integer Taka Arithmetic (`app/banking/ledger.py`)

- Every balance (`opening_balance`, `available_balance`, `reserved_balance`) and transaction `amount` is a strict Python `int` representing Taka. Floats and booleans are rejected (`TypeError`), and negative amounts are rejected (`ValueError`).
- Every account tracks:
  - `available_balance`: spendable balance returned as `balance_after` on money events.
  - `reserved_balance`: funds currently locked by `OPEN` holds.
  - `frozen`: boolean flag; once set to `True` by `freeze_account()`, it remains `True` for the rest of the night (permanent).
- **Credits (`credit_account`)**: add `amount` to `available_balance` **even if the account is frozen**.
- **Debits (`debit_account`)**: assert `available_balance >= amount` and subtract `amount` from `available_balance`.
- **Holds (`reserve_hold`)**: assert `available_balance >= amount`, move `amount` from `available_balance` to `reserved_balance`, store an `OPEN` `HoldRecord` under `session_state.holds[event.seq]`, and increment `session_state.hourly_hold_counts[dhaka_hour_key(event.ts)]` by `1`.

## 2. Hold Capacity per Dhaka Clock Hour (`app/banking/ledger.py`)

- `dhaka_hour_key(ts)` converts `event.ts` to Asia/Dhaka (`UTC+06:00`) and formats it as `YYYY-MM-DDTHH`.
- `has_hold_capacity(session_state, ts)` returns `True` iff `hourly_hold_counts.get(hour_key, 0) < config.hold_capacity_per_hour`.
- Capacity is strictly monotonic within a clock hour: **resolving a hold via `ANALYST_VERDICT` never decrements `hourly_hold_counts`**.
- Crossing into the next Dhaka clock hour starts a fresh counter at `0`.

## 3. Exact 7-Step Money Decision Pipeline (`app/banking/decision_pipeline.py`)

`execute_money_pipeline(event, session_state, build_facts_fn, evaluate_rules_fn)` enforces the exact Problem Statement §10.2 order:

1. **Money Coming In (`SALARY_CREDIT`, `REMITTANCE_IN`)**:
   - Credit `account_id` immediately (even if frozen).
   - Return `APPROVE`, `reason_codes=["NONE"]`, `matched_rules=[]`, `actions=[]`, `balance_after`, `explanation`.
   - Does **not** evaluate rules and omits `facts`.
2. **Frozen Account (`account.frozen is True`)**:
   - Checked **before** available funds.
   - Return `DECLINE`, `reason_codes=["ACCOUNT_FROZEN"]`, `matched_rules=[]`, `actions=[]`, `balance_after=account.available_balance`, `explanation`.
   - Does **not** evaluate rules and omits `facts`.
3. **Available Funds (`account.available_balance < amount`)**:
   - Return `DECLINE`, `reason_codes=["INSUFFICIENT_FUNDS"]`, `matched_rules=[]`, `actions=[]`, `balance_after=account.available_balance`, `explanation`.
   - Does **not** evaluate rules and omits `facts`.
4. **Rule Engine**:
   - Compute `facts_result = build_facts_fn(event, session_state, session_state.active_ruleset)`.
   - Evaluate `eval_res = evaluate_rules_fn(session_state.active_ruleset, facts_result.all_values, session_state.default_decision, session_state.default_reason)`.
5. **Hold Capacity Check**:
   - If `decision == "HOLD"` and `not has_hold_capacity(session_state, event.ts)`:
     - Override `decision = "APPROVE"`.
     - Override `reason_codes = ["HOLD_CAPACITY_EXCEEDED"]`.
     - Preserve `matched_rules` unchanged.
6. **Freeze Action**:
   - Only if final `decision == "DECLINE"` and `eval_res.should_freeze`:
     - Emit `actions = [{"type": "FREEZE", "account_id": account_id}]`.
     - Call `freeze_account(session_state, account_id)`.
   - Otherwise `actions = []`.
7. **Apply Money Effect**:
   - `APPROVE`: debit `account_id`. If `event.type == TRANSFER` and `rail == "INTERNAL"`, immediately credit `counterparty.account_id`.
   - `HOLD`: call `reserve_hold(session_state, event)`. For `INTERNAL` transfers, the receiving `A-` account is **not** credited yet.
   - `DECLINE`: no balance mutation.
   - Return response with `decision`, `reason_codes`, `matched_rules`, `actions`, `balance_after`, `facts` (`facts_result.echo_facts`), and Night 0-style `explanation`.

## 4. Analyst Verdict Resolution (`app/banking/analyst_verdict.py`)

`process_analyst_verdict(event, session_state)` always returns the exact ACK payload `{"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}` and applies two independent effects:

1. **Confirmed Fraud Payee Learning (PS §10.4)**:
   - If `verdict == "FRAUD"` and `ref_seq` points to a processed `TRANSFER` in `session_state.processed_events_by_seq`, add `counterparty.account_id` to `session_state.confirmed_fraud_payees` regardless of whether that transfer was originally `APPROVE`, `HOLD`, or `DECLINE`.
2. **Open Hold Resolution (PS §10.3–10.4)**:
   - Only applies if `session_state.holds.get(ref_seq)` exists and has `status == "OPEN"`:
     - `FRAUD`: subtract `hold.amount` from `reserved_balance`, add `hold.amount` back to `available_balance`, set `hold.status = "RELEASED"`, `hold.verdict_seq = event.seq`. Does **not** restore hourly hold capacity.
     - `LEGIT`: subtract `hold.amount` from `reserved_balance`, set `hold.status = "CAPTURED"`, `hold.verdict_seq = event.seq`. If `hold.event_type == TRANSFER`, `hold.rail == "INTERNAL"`, and `hold.counterparty_account_id` is set, credit the receiving `A-` account now.
   - Any other case (already resolved hold, non-HOLD event, skipped/future/unknown `ref_seq`, or non-money event) has **no money effect**.
