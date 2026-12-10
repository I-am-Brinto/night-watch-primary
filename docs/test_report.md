# Night Watch — QA, Night 0 & Adversarial Test Report

## Summary

All unit, protocol, banking, feature, rule-engine, Night 0 replay, and adversarial HTTP integration tests pass with **0 failures** and **0 production defects** found.

- **Total tests:** 162 passed, 0 failed, 0 skipped
- **Total suite runtime:** 1.50 s (`pytest -v`)
- **Night 0 replay:** 7/7 deliveries matched exact status, decision, reason codes, matched rules, actions, `balance_after`, `facts`, and `explanation` (including out-of-order wave `[4, 3]`)

---

## Commands Executed

1. Full test suite:
   ```bash
   .venv/bin/pytest -v
   ```
   **Result:** `162 passed, 1 warning in 1.50s`

2. Integration test suite only:
   ```bash
   .venv/bin/pytest -v tests/integration/
   ```
   **Result:** `10 passed in 0.51s`

3. Official Night 0 replay script (local ASGI transport):
   ```bash
   .venv/bin/python scripts/replay_night0.py
   ```
   **Result:** `ALL 7 NIGHT 0 DELIVERIES PASSED EXACTLY!` (exit code `0`)

---

## Module-by-Module Test Breakdown

| Test Module | Tests | Passed | Failed |
|---|---:|---:|---:|
| `tests/api/test_validation.py` | 67 | 67 | 0 |
| `tests/banking/test_ledger.py` | 23 | 23 | 0 |
| `tests/features/test_features.py` | 15 | 15 | 0 |
| `tests/protocol/test_protocol.py` | 15 | 15 | 0 |
| `tests/rules/test_compiler_and_evaluator.py` | 32 | 32 | 0 |
| `tests/integration/test_night0.py` | 1 | 1 | 0 |
| `tests/integration/test_concurrency_and_edges.py` | 9 | 9 | 0 |
| **Total** | **162** | **162** | **0** |

---

## Night 0 Replay Latency & Exact Verification

Measured via `.venv/bin/python scripts/replay_night0.py` against in-process ASGI (`create_app()`):

| Delivery | Wave | HTTP Status | Decision | Latency |
|---|---|---:|---|---:|
| `GET /health` | — | 200 | `{"status": "ok"}` | — |
| `seq=1` (`SESSION_START`) | `seq` | 200 | `ACK` | 10.9 ms |
| `seq=2` (`LOGIN`) | `seq` | 200 | `ACK` | 0.5 ms |
| `seq=4` (`SIM_SWAP`, arrived before `seq=3`) | `ooo` (block 0) | 200 | `ACK` | 32.1 ms (includes 30 ms stagger) |
| `seq=3` (`LOGIN`, arrived 30 ms after `seq=4`) | `ooo` (block 0) | 200 | `ACK` | 0.5 ms |
| `seq=5` (`RULES_UPDATE`) | `seq` | 200 | `ACK` | 3.5 ms |
| `seq=6` (`TRANSFER`) | `seq` | 200 | `HOLD` | 0.5 ms |
| `seq=7` (`SESSION_END`) | `seq` | 200 | `ACK` | 0.4 ms |

### Night 0 `seq=6` Verified Payload
- `status`: `200`
- `decision`: `"HOLD"`
- `reason_codes`: `["ACCOUNT_TAKEOVER"]`
- `matched_rules`: `["R-ATO-03"]`
- `actions`: `[]`
- `balance_after`: `65000`
- `facts`: `{"f.mins_since_sim_swap": 15, "counterparty.is_new": True, "f.out_count_10m": 0, "f.failed_logins_45m": 2}`
- `explanation`: `"HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: f.mins_since_sim_swap=15, counterparty.is_new=true, f.out_count_10m=0, f.failed_logins_45m=2."`
- Duplicate `seq=6` replayed after `seq=7`: returns exact cached `200` status and body.
- Mutated `seq=6` (`amount: 15001`): returns `409 {"error": "PAYLOAD_MISMATCH"}`.

---

## Adversarial & Concurrency Integration Coverage (`tests/integration/test_concurrency_and_edges.py`)

| # | Test Case | Status | Key Assertions Verified |
|---:|---|---|---|
| 1 | `test_simultaneous_rush_hour_withdrawals_no_overspending` | PASS | 30 concurrent 5,000 Taka transfers against 50,000 balance -> exactly 10 `APPROVE` (`seqs 2..11`, balance 45,000 -> 0), exactly 20 `DECLINE` (`["INSUFFICIENT_FUNDS"]`, balance 0), zero negative balances, elapsed well under 8 s. |
| 2 | `test_multi_session_isolation` | PASS | 5 concurrent interleaved sessions (`S-ISO-1`..`S-ISO-5`) with identical account/customer/payee IDs show zero cross-session leakage of balances, rules, freezes, or `confirmed_fraud` payees. |
| 3 | `test_gap_timeout_and_stale_seq_over_http` | PASS | `gap_timeout_ms=100`; `seq=3` (skipping `seq=2`) completes after ~100 ms; late `seq=2` returns `409 {"error": "STALE_SEQ"}`. |
| 4 | `test_invalid_400_does_not_consume_seq` | PASS | `400 MISSING_FIELD` and `400 UNKNOWN_ACCOUNT` on `seq=2` do not consume `seq=2`; subsequent valid `seq=2` succeeds with `200 APPROVE`. |
| 5 | `test_compilation_failed_on_session_start_keeps_session_and_falls_back` | PASS | Unparseable `SESSION_START` ruleset returns `422 {"error": "COMPILATION_FAILED"}`, caches/consumes `seq=1`, keeps session & accounts created, and `seq=2` falls back to default `APPROVE`. |
| 6 | `test_compilation_failed_on_rules_update_retains_previous_ruleset` | PASS | Unparseable `RULES_UPDATE` returns `422 {"error": "COMPILATION_FAILED"}`, consumes `seq=2`, and retains the previous active ruleset for `seq=3`. |
| 7 | `test_internal_transfer_hold_analyst_verdict_and_confirmed_fraud` | PASS | Held `INTERNAL` transfer reserves sender funds without crediting receiver until `LEGIT`; `FRAUD` releases sender funds and teaches `counterparty.confirmed_fraud == True` for subsequent transfers. |
| 8 | `test_hold_capacity_per_dhaka_hour_and_non_refill` | PASS | `hold_capacity_per_hour=1`: 1st `HOLD` consumes slot; `FRAUD` resolution does not refill slot; 2nd `HOLD` in same Dhaka hour downgrades to `APPROVE` with `["HOLD_CAPACITY_EXCEEDED"]` preserving `matched_rules`; 3rd `HOLD` in next Dhaka hour (`+1h`) succeeds as `HOLD`. |
| 9 | `test_freeze_permanence_and_money_in_into_frozen_account` | PASS | `DECLINE` with freeze emits `[{"type": "FREEZE", "account_id": "A-1"}]`; subsequent `SALARY_CREDIT` still `APPROVE`s and credits balance; subsequent `TRANSFER` is permanently `DECLINE`d with `["ACCOUNT_FROZEN"]`. |

---

## Discovered Issues & Notes

- **Production defects found:** None. All protocol, concurrency, ledger, feature, and rule-engine invariants held under adversarial HTTP testing.
- **Non-blocking warnings observed during pytest execution:**
  1. `pytest_asyncio` emits `PytestDeprecationWarning` because `asyncio_default_fixture_loop_scope` is unset in `pyproject.toml`.
  2. `fastapi/testclient.py` emits `StarletteDeprecationWarning` (`Using httpx with starlette.testclient is deprecated`).
