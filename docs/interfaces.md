# Night Watch — Canonical Interfaces & File Ownership (Wave 0)

## Dependency Rule (Strictly One-Directional)
`API (app/api, app/main.py)` -> `Core (app/core)` -> `Domain (app/rules, app/features, app/banking)` -> `State (app/state/models.py)`

Domain modules MUST NOT import FastAPI or `app/api`.

## Shared Canonical Contracts

### A. Canonical Event (`app/state/models.py`)
`CanonicalEvent(session_id, seq, type, ts, ts_raw, received_at, received_at_raw, raw_payload, canonical_payload_json)`

### B. SessionState (`app/state/models.py`)
Isolated per `session_id`: `config`, `active_ruleset`, `default_decision`, `default_reason`, `next_expected_seq`, `pending_events`, `skipped_seqs`, `gap_timer_handle`, `gap_timer_target_seq`, `lock`, `response_cache`, `history`, `processed_events_by_seq`, `accounts`, `customer_to_account`, `holds`, `hourly_hold_counts`, `confirmed_fraud_payees`, feature indexes.

### C. Rule Interfaces (`app/rules/`)
- `compile_ruleset(raw_ruleset: dict[str, Any]) -> CompiledRuleset` (raises `CompilationError` on failure)
- `evaluate_rules(compiled_ruleset: CompiledRuleset | None, facts: dict[str, Any], default_decision: str, default_reason: str) -> RuleEvaluationResult`
- AST types: `app/rules/ast_schema.py`
- Keyword registry: `app/features/keyword_registry.py` (SINGLE source of truth)

### D. Feature Interface (`app/features/`)
- `build_required_facts(event: CanonicalEvent, session_state: SessionState, active_ruleset: CompiledRuleset | None) -> FactsResult`
- `record_event_in_history(session_state: SessionState, event: CanonicalEvent, decision: str, reason_codes: list[str]) -> None`

### E. Banking / Ledger Interface (`app/banking/`)
- `execute_money_pipeline(event: CanonicalEvent, session_state: SessionState, build_facts_fn, evaluate_rules_fn) -> dict[str, Any]`
- `process_analyst_verdict(event: CanonicalEvent, session_state: SessionState) -> dict[str, Any]`

### F. Protocol / Sequencer Interface (`app/core/`)
- `SessionManager` (`app/core/session_manager.py`): manages isolated `SessionState` instances.
- `EventSequencer` (`app/core/event_sequencer.py`): handles idempotency, payload mismatch, stale seq, pending duplicate coalescing, out-of-order buffering, 1500ms gap timer, and ordered execution via `process_ordered_event(event, session_state) -> (status_code, body)`.
- `validate_request(raw_body: bytes) -> CanonicalEvent` (`app/core/request_validation.py`): stateless 400 validation.
- `build_ack_response()`, `build_money_response(...)`, `build_explanation(...)` (`app/core/response_builder.py`).

## Specialist File Ownership & Task Board

| Task | Owner | Files Owned | Dependencies | Status |
|---|---|---|---|---|
| T0 | Agent 0 (Orchestrator) | `app/state/models.py`, `app/rules/ast_schema.py`, `app/features/keyword_registry.py`, `docs/interfaces.md`, `docs/specification_matrix.md` | Sources | DONE |
| T1 | Agent 2 (Rule Compiler & Evaluator) | `app/rules/compiler.py`, `app/rules/evaluator.py`, `app/rules/policy.py`, `tests/rules/test_compiler_and_evaluator.py`, `docs/rule_compiler.md` | T0 | READY |
| T2 | Agent 4 (Feature Engine) | `app/features/builtins.py`, `app/features/feature_engine.py`, `tests/features/test_features.py`, `docs/feature_registry.md` | T0 | READY |
| T3 | Agent 5 (Banking Ledger) | `app/banking/__init__.py`, `app/banking/ledger.py`, `app/banking/decision_pipeline.py`, `app/banking/analyst_verdict.py`, `tests/banking/test_ledger.py`, `docs/ledger_semantics.md` | T0 | READY |
| T4 | Agent 6 (API & Validation) | `app/core/__init__.py`, `app/core/request_validation.py`, `app/core/response_builder.py`, `app/api/__init__.py`, `app/api/health.py`, `app/api/decide.py`, `tests/api/test_validation.py`, `docs/api_contract.md` | T0 | READY |
| T5 | Agent 3 (Protocol & Sequencer) | `app/core/session_manager.py`, `app/core/idempotency.py`, `app/core/event_sequencer.py`, `tests/protocol/test_protocol.py`, `docs/event_protocol.md` | T0 | READY |
| T6 | Agent 8 (DevOps & Docs) | `Dockerfile`, `.env.example`, `README.md`, `docs/deployment.md` | T0 | READY |
| T7 | Agent 0 + Agent 7 (Integration & QA) | `app/core/event_router.py`, `app/main.py`, `scripts/replay_night0.py`, `tests/integration/test_night0.py`, `tests/integration/test_concurrency_and_edges.py`, `docs/test_report.md` | T1-T6 | PENDING |
