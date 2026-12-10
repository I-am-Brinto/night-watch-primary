# Night Watch — Official Specification Traceability Matrix

## Verified Requirements (Problem Statement + Night 0 + Rulebook)

| Req ID | Requirement | Official Source | Module | Test |
|---|---|---|---|---|
| R-API-01 | `GET /health` returns HTTP 200 `{"status":"ok"}` | PS §5 (p.6) | `app/api/health.py` | `tests/api/test_validation.py` |
| R-API-02 | `POST /decide` receives JSON event and returns synchronous JSON response | PS §5 (p.6) | `app/api/decide.py` | `tests/integration/test_night0.py` |
| R-ERR-01 | `400 MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT` | PS §8.4 (p.12) | `app/core/request_validation.py`, `app/core/event_router.py` | `tests/api/test_validation.py` |
| R-ERR-02 | `400` changes no state, is not stored, does not consume `seq` | PS §8.4 (p.12) | `app/core/event_sequencer.py` | `tests/protocol/test_protocol.py` |
| R-ERR-03 | `409 PAYLOAD_MISMATCH`, `409 STALE_SEQ` | PS §8.4 (p.12) | `app/core/idempotency.py`, `app/core/event_sequencer.py` | `tests/protocol/test_protocol.py` |
| R-ERR-04 | `422 COMPILATION_FAILED` on `SESSION_START`/`RULES_UPDATE` DOES consume `seq`; `SESSION_START` keeps session/accounts with default ruleset; `RULES_UPDATE` keeps previous ruleset | PS §5.1, §8.4 (pp.6,12), Master Pipeline §2D/§5 | `app/core/event_router.py` | `tests/integration/test_concurrency_and_edges.py` |
| R-SEQ-01 | Order by `seq = 1..N`, never `received_at`; `ts` strictly increasing with `seq` | PS §6, §7.2 (pp.7-8) | `app/core/event_sequencer.py` | `tests/protocol/test_protocol.py` |
| R-SEQ-02 | `gap_timeout_ms = 1500` ms buffer for missing `seq`; skip on timeout; late arrival returns `409 STALE_SEQ` | PS §6.2, §7.7, §8.4 | `app/core/event_sequencer.py` | `tests/protocol/test_protocol.py` |
| R-SEQ-03 | Duplicate `(session_id, seq)` with same payload returns exact stored status & body (including pending duplicate coalescing) | PS §6 (p.7), §11 (p.15) | `app/core/idempotency.py`, `app/core/event_sequencer.py` | `tests/protocol/test_protocol.py` |
| R-ISO-01 | Complete session isolation per `session_id`; concurrent sessions progress independently | PS §2, §6 (pp.5,7) | `app/core/session_manager.py` | `tests/integration/test_concurrency_and_edges.py` |
| R-EVT-01 | All 15 event types and required/optional fields (`memo` optional/nullable; `counterparty.first_seen` key required, value date or `null`; unknown extra fields ignored) | PS §7.2-7.7 (pp.8-10) | `app/core/request_validation.py` | `tests/api/test_validation.py` |
| R-RSP-01 | Non-money ACK exact body: `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}` | PS §8.2 (p.11), Night 0 | `app/core/response_builder.py` | `tests/integration/test_night0.py` |
| R-RSP-02 | Money response includes `balance_after` (int), `explanation` (str), and `facts` (when reaching rules: only built-in facts & `f.*` read by enabled rules, `null` if missing; NO `event.*`, NO disabled rules' facts) | PS §8.1-8.2 (p.11), Night 0 seq 6 | `app/core/response_builder.py`, `app/features/feature_engine.py` | `tests/integration/test_night0.py` |
| R-BNK-01 | 7-step decision pipeline: 1. Money In -> 2. Frozen -> 3. Funds -> 4. Rules -> 5. Hold capacity -> 6. Freeze -> 7. Apply & store | PS §10.2 (p.13) | `app/banking/decision_pipeline.py` | `tests/banking/test_ledger.py` |
| R-BNK-02 | Integer Taka arithmetic; money-in always credited even into frozen account; `APPROVE` debits, `HOLD` reserves, `DECLINE` mutates nothing | PS §10.1 (p.13) | `app/banking/ledger.py` | `tests/banking/test_ledger.py` |
| R-BNK-03 | `INTERNAL` transfer credits receiver immediately on `APPROVE`; on `HOLD`, credits receiver ONLY when analyst sends `LEGIT` | PS §10.1, §10.4 (pp.13-14) | `app/banking/ledger.py`, `app/banking/analyst_verdict.py` | `tests/banking/test_ledger.py` |
| R-BNK-04 | Hold capacity: max `hold_capacity_per_hour` final HOLDs per Dhaka clock hour of event `ts`; exhausted -> `APPROVE` with `["HOLD_CAPACITY_EXCEEDED"]` (preserving `matched_rules`); capacity never refills when resolved | PS §10.2 step 5, §10.3 (pp.13-14) | `app/banking/decision_pipeline.py`, `app/banking/ledger.py` | `tests/banking/test_ledger.py` |
| R-BNK-05 | `ANALYST_VERDICT`: open HOLD + `FRAUD` releases funds; open HOLD + `LEGIT` captures (& credits INTERNAL receiver); `FRAUD` on any `TRANSFER` sets `counterparty.confirmed_fraud = true` regardless of original decision; repeated/ineligible verdicts have no money effect | PS §10.4 (p.14) | `app/banking/analyst_verdict.py` | `tests/banking/test_ledger.py` |
| R-BNK-06 | `FREEZE`: only when final decision is `DECLINE` AND any matched `DECLINE` rule has `freeze=true`; lasts rest of night; cannot be undone | PS §10.2 step 6, §10.5 (pp.13-14) | `app/banking/decision_pipeline.py` | `tests/banking/test_ledger.py` |
| R-RUL-01 | Deterministic rule compiler + AST evaluator; strict JSON typing; Unicode NFC + lowercase for `contains_any`; sorted by `(priority asc, id code-point asc)`; `stop` flag halts further rule evaluation | Master Pipeline §2F, §5, Night 0 | `app/rules/compiler.py`, `app/rules/evaluator.py` | `tests/rules/test_compiler_and_evaluator.py` |
| R-DEP-01 | Single Uvicorn worker, binds to `$PORT`, Dockerized, 8s per-request budget | PS §12 (p.15), Master Pipeline §4 | `Dockerfile`, `app/main.py` | `docs/deployment.md` |

## Official `Night_Watch_Rule_Language.pdf` Sync Status
- **100% Synced with `Night_Watch_Rule_Language.pdf` (§1.1–§1.8, §2 pp. 1–16)**:
  - All **36 `event.*` fields**, **8 built-in facts**, and **49 `f.*` temporal features** are implemented in `app/features/keyword_registry.py`, `app/features/builtins.py`, and `app/features/feature_engine.py` with exact official grouping keys, windows, filters, `include_current` flags, and empty behaviors.
  - All **§1.4 operator semantics** (`is_missing` ignores value; `in`/`not_in` empty & mixed-type arrays; `contains_any` Unicode NFC + lowercase + `""` match; strict JSON typing) are enforced in `app/rules/evaluator.py`.
  - **§1.6 item 5 unknown-keyword-as-missing** (no spurious 422 on undefined concepts/windows) and **§1.7 spoken conventions** (typed mismatches, empty groups/lists, exact Night 0 R-1/R-2 p. 8 ASTs) are enforced in `app/rules/compiler.py`.
- **Isolated Policy** (`app/rules/policy.py`):
  - Multi-rule combination when multiple continuing (`stop=false`) rules match with different decisions uses `DECLINE > HOLD > APPROVE` precedence and evaluation-order deduplicated `reason_codes`.
