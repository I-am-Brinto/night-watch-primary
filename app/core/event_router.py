"""Canonical ordered event router integrating Rules, Features, and Banking."""

from __future__ import annotations

import logging
from typing import Any

from app.banking.analyst_verdict import process_analyst_verdict
from app.banking.decision_pipeline import execute_money_pipeline
from app.core.response_builder import build_ack_response, build_error_response
from app.features.feature_engine import build_required_facts, record_event_in_history
from app.rules.compiler import compile_ruleset
from app.rules.evaluator import evaluate_rules
from app.state.models import (
    CanonicalEvent,
    CompilationError,
    EventType,
    SessionState,
)

logger = logging.getLogger("night_watch.router")


def process_ordered_event(
    event: CanonicalEvent,
    session_state: SessionState,
) -> tuple[int, dict[str, Any]]:
    """Process one validated event in strict seq order under session_state.lock.

    Returns (http_status_code, exact_response_body).
    """
    etype = event.type

    if etype == EventType.SESSION_START:
        raw_rules = event.raw_payload["config"]["rules"]
        try:
            compiled = compile_ruleset(raw_rules)
        except CompilationError as exc:
            logger.warning(
                "SESSION_START compilation failed for session=%s seq=%s: %s",
                event.session_id,
                event.seq,
                exc.detail,
            )
            session_state.active_ruleset = None
            session_state.processed_events_by_seq[event.seq] = event
            return 422, build_error_response("COMPILATION_FAILED")

        session_state.active_ruleset = compiled
        session_state.default_decision = compiled.default_decision
        session_state.default_reason = compiled.default_reason
        record_event_in_history(session_state, event, "ACK", ["NONE"])
        return 200, build_ack_response()

    if etype == EventType.RULES_UPDATE:
        raw_rules = event.raw_payload["rules"]
        try:
            compiled = compile_ruleset(raw_rules)
        except CompilationError as exc:
            logger.warning(
                "RULES_UPDATE compilation failed for session=%s seq=%s: %s",
                event.session_id,
                event.seq,
                exc.detail,
            )
            # Retain previous active_ruleset; 422 consumes seq turn.
            session_state.processed_events_by_seq[event.seq] = event
            return 422, build_error_response("COMPILATION_FAILED")

        session_state.active_ruleset = compiled
        session_state.default_decision = compiled.default_decision
        session_state.default_reason = compiled.default_reason
        record_event_in_history(session_state, event, "ACK", ["NONE"])
        return 200, build_ack_response()

    if etype == EventType.ANALYST_VERDICT:
        body = process_analyst_verdict(event, session_state)
        record_event_in_history(session_state, event, "ACK", ["NONE"])
        return 200, body

    if etype == EventType.SESSION_END:
        session_state.ended = True
        record_event_in_history(session_state, event, "ACK", ["NONE"])
        return 200, build_ack_response()

    if event.is_money_event:
        body = execute_money_pipeline(
            event=event,
            session_state=session_state,
            build_facts_fn=build_required_facts,
            evaluate_rules_fn=evaluate_rules,
        )
        record_event_in_history(
            session_state,
            event,
            body["decision"],
            body["reason_codes"],
        )
        return 200, body

    # Non-money operational events: LOGIN, SIM_SWAP, DEVICE_CHANGE, PASSWORD_RESET, BENEFICIARY_ADD
    record_event_in_history(session_state, event, "ACK", ["NONE"])
    return 200, build_ack_response()
