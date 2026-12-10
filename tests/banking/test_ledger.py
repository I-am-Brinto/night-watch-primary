"""Comprehensive unit tests for Night Watch banking ledger, verdict resolution, and 7-step pipeline."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.banking import (
    DHAKA_TZ,
    credit_account,
    debit_account,
    dhaka_hour_key,
    execute_money_pipeline,
    format_explanation,
    freeze_account,
    has_hold_capacity,
    process_analyst_verdict,
    reserve_hold,
)
from app.state.models import (
    AccountState,
    CanonicalEvent,
    EventType,
    FactsResult,
    RuleEvaluationResult,
    SessionConfig,
    SessionState,
)


def _make_session(
    *,
    accounts: dict[str, tuple[str, int, bool]] | None = None,
    hold_capacity_per_hour: int = 2,
) -> SessionState:
    config = SessionConfig(
        night_start=datetime(2026, 12, 10, 22, 30, 0, tzinfo=DHAKA_TZ),
        night_end=datetime(2026, 12, 11, 4, 0, 0, tzinfo=DHAKA_TZ),
        hold_capacity_per_hour=hold_capacity_per_hour,
        gap_timeout_ms=1500,
    )
    state = SessionState(session_id="S-TEST", config=config)
    acct_spec = accounts or {
        "A-101": ("C-101", 80_000, False),
        "A-202": ("C-202", 25_000, False),
    }
    for acct_id, (cust_id, balance, frozen) in acct_spec.items():
        state.accounts[acct_id] = AccountState(
            account_id=acct_id,
            customer_id=cust_id,
            opening_balance=balance,
            available_balance=balance,
            reserved_balance=0,
            frozen=frozen,
        )
        state.customer_to_account[cust_id] = acct_id
    return state


def _make_event(
    seq: int,
    event_type: EventType,
    ts: datetime,
    payload: dict[str, Any],
) -> CanonicalEvent:
    full_payload = {
        "session_id": "S-TEST",
        "seq": seq,
        "type": event_type.value,
        "ts": ts.isoformat(),
        "received_at": ts.isoformat(),
        **payload,
    }
    return CanonicalEvent(
        session_id="S-TEST",
        seq=seq,
        type=event_type,
        ts=ts,
        ts_raw=ts.isoformat(),
        received_at=ts,
        received_at_raw=ts.isoformat(),
        raw_payload=full_payload,
        canonical_payload_json=json.dumps(full_payload, sort_keys=True),
    )


def _make_transfer(
    seq: int,
    ts: datetime,
    *,
    account_id: str = "A-101",
    customer_id: str = "C-101",
    amount: int = 15_000,
    rail: str = "NPSB",
    counterparty_id: str = "X-771",
) -> CanonicalEvent:
    return _make_event(
        seq=seq,
        event_type=EventType.TRANSFER,
        ts=ts,
        payload={
            "customer": {"id": customer_id},
            "account_id": account_id,
            "rail": rail,
            "counterparty": {
                "account_id": counterparty_id,
                "bank": "Internal" if rail == "INTERNAL" else "Eastern Bank",
                "name": "Receiver",
                "first_seen": None,
            },
            "amount": amount,
        },
    )


def _stub_facts(echo: dict[str, Any] | None = None):
    echo_dict = echo if echo is not None else {"f.out_count_10m": 0}

    def _build(event: CanonicalEvent, state: SessionState, ruleset: Any) -> FactsResult:
        return FactsResult(all_values=dict(echo_dict), echo_facts=dict(echo_dict))

    return _build


def _stub_eval(
    decision: str = "APPROVE",
    reason_codes: list[str] | None = None,
    matched_rules: list[str] | None = None,
    should_freeze: bool = False,
    used_default: bool = False,
):
    reasons = reason_codes if reason_codes is not None else ["NONE"]
    rules = matched_rules if matched_rules is not None else []

    def _eval(
        ruleset: Any,
        all_values: dict[str, Any],
        default_decision: str,
        default_reason: str,
    ) -> RuleEvaluationResult:
        return RuleEvaluationResult(
            decision=decision,
            reason_codes=list(reasons),
            matched_rules=list(rules),
            should_freeze=should_freeze,
            used_default=used_default,
        )

    return _eval


# ---------------------------------------------------------------------------
# 1. Ledger Primitives
# ---------------------------------------------------------------------------


class TestLedgerPrimitives:
    def test_dhaka_hour_key_conversions(self) -> None:
        # Already in UTC+06:00
        ts_dhaka = datetime(2026, 12, 10, 23, 45, 12, tzinfo=DHAKA_TZ)
        assert dhaka_hour_key(ts_dhaka) == "2026-12-10T23"

        # UTC timestamp that crosses midnight into next day in Dhaka
        ts_utc = datetime(2026, 12, 10, 18, 5, 0, tzinfo=timezone.utc)
        assert dhaka_hour_key(ts_utc) == "2026-12-11T00"

        # Negative offset (-05:00) -> +11 hours in Dhaka
        ts_est = datetime(2026, 12, 10, 13, 30, 0, tzinfo=timezone(timedelta(hours=-5)))
        assert dhaka_hour_key(ts_est) == "2026-12-11T00"

    def test_credit_and_debit_integer_taka(self) -> None:
        state = _make_session()
        assert credit_account(state, "A-101", 20_000) == 100_000
        assert state.accounts["A-101"].available_balance == 100_000
        assert isinstance(state.accounts["A-101"].available_balance, int)

        assert debit_account(state, "A-101", 100_000) == 0
        assert state.accounts["A-101"].available_balance == 0

    def test_credit_into_frozen_account_succeeds(self) -> None:
        state = _make_session(accounts={"A-101": ("C-101", 10_000, True)})
        assert credit_account(state, "A-101", 5_000) == 15_000
        assert state.accounts["A-101"].frozen is True

    def test_debit_insufficient_funds_asserts(self) -> None:
        state = _make_session(accounts={"A-101": ("C-101", 5_000, False)})
        with pytest.raises(AssertionError):
            debit_account(state, "A-101", 5_001)

    def test_rejects_float_and_bool_amounts(self) -> None:
        state = _make_session()
        with pytest.raises(TypeError):
            credit_account(state, "A-101", 100.5)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            debit_account(state, "A-101", True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            credit_account(state, "A-101", -10)

    def test_reserve_hold_and_capacity_per_dhaka_hour(self) -> None:
        state = _make_session(hold_capacity_per_hour=2)
        ts_h23_a = datetime(2026, 12, 10, 23, 10, 0, tzinfo=DHAKA_TZ)
        ts_h23_b = datetime(2026, 12, 10, 23, 59, 59, tzinfo=DHAKA_TZ)
        ts_h00 = datetime(2026, 12, 11, 0, 0, 1, tzinfo=DHAKA_TZ)

        assert has_hold_capacity(state, ts_h23_a) is True

        ev1 = _make_transfer(10, ts_h23_a, amount=10_000, rail="INTERNAL", counterparty_id="A-202")
        bal1 = reserve_hold(state, ev1)
        assert bal1 == 70_000
        assert state.accounts["A-101"].reserved_balance == 10_000
        assert state.hourly_hold_counts["2026-12-10T23"] == 1
        assert state.holds[10].status == "OPEN"
        assert state.holds[10].rail == "INTERNAL"
        assert state.holds[10].counterparty_account_id == "A-202"
        assert has_hold_capacity(state, ts_h23_b) is True

        ev2 = _make_transfer(11, ts_h23_b, amount=5_000)
        bal2 = reserve_hold(state, ev2)
        assert bal2 == 65_000
        assert state.accounts["A-101"].reserved_balance == 15_000
        assert state.hourly_hold_counts["2026-12-10T23"] == 2
        assert has_hold_capacity(state, ts_h23_b) is False

        # Next Dhaka clock hour has fresh capacity
        assert has_hold_capacity(state, ts_h00) is True

    def test_freeze_account_is_permanent(self) -> None:
        state = _make_session()
        assert state.accounts["A-101"].frozen is False
        freeze_account(state, "A-101")
        assert state.accounts["A-101"].frozen is True


# ---------------------------------------------------------------------------
# 2. 7-Step Money Decision Pipeline (PS §10.2)
# ---------------------------------------------------------------------------


class TestDecisionPipeline:
    @pytest.mark.parametrize("event_type", [EventType.SALARY_CREDIT, EventType.REMITTANCE_IN])
    def test_step1_money_in_credits_even_frozen_without_rules_or_facts(
        self, event_type: EventType
    ) -> None:
        state = _make_session(accounts={"A-101": ("C-101", 10_000, True)})
        ts = datetime(2026, 12, 10, 23, 0, 0, tzinfo=DHAKA_TZ)
        ev = _make_event(
            seq=2,
            event_type=event_type,
            ts=ts,
            payload={"customer": {"id": "C-101"}, "account_id": "A-101", "amount": 25_000},
        )

        def _must_not_run(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Rules/facts must NOT run for money-in events")

        resp = execute_money_pipeline(ev, state, _must_not_run, _must_not_run)
        assert resp["decision"] == "APPROVE"
        assert resp["reason_codes"] == ["NONE"]
        assert resp["matched_rules"] == []
        assert resp["actions"] == []
        assert resp["balance_after"] == 35_000
        assert "facts" not in resp
        assert isinstance(resp["explanation"], str) and resp["explanation"]
        assert state.accounts["A-101"].available_balance == 35_000
        assert state.accounts["A-101"].frozen is True

    def test_step2_frozen_takes_precedence_over_insufficient_funds(self) -> None:
        # Both frozen=True AND available_balance (1000) < amount (50000)
        state = _make_session(accounts={"A-101": ("C-101", 1_000, True)})
        ts = datetime(2026, 12, 10, 23, 5, 0, tzinfo=DHAKA_TZ)
        ev = _make_transfer(seq=3, ts=ts, amount=50_000)

        def _must_not_run(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Rules/facts must NOT run for frozen account")

        resp = execute_money_pipeline(ev, state, _must_not_run, _must_not_run)
        assert resp["decision"] == "DECLINE"
        assert resp["reason_codes"] == ["ACCOUNT_FROZEN"]
        assert resp["matched_rules"] == []
        assert resp["actions"] == []
        assert resp["balance_after"] == 1_000
        assert "facts" not in resp

    def test_step3_insufficient_funds_declines_without_rules_or_facts(self) -> None:
        state = _make_session(accounts={"A-101": ("C-101", 10_000, False)})
        ts = datetime(2026, 12, 10, 23, 10, 0, tzinfo=DHAKA_TZ)
        ev = _make_transfer(seq=4, ts=ts, amount=10_001)

        def _must_not_run(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Rules/facts must NOT run when funds are insufficient")

        resp = execute_money_pipeline(ev, state, _must_not_run, _must_not_run)
        assert resp["decision"] == "DECLINE"
        assert resp["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        assert resp["matched_rules"] == []
        assert resp["actions"] == []
        assert resp["balance_after"] == 10_000
        assert "facts" not in resp

    def test_step4_and_step7_night0_seq6_hold_and_explanation_format(self) -> None:
        state = _make_session(
            accounts={"A-113": ("C-113", 80_000, False)},
            hold_capacity_per_hour=5,
        )
        ts = datetime(2026, 12, 10, 23, 20, 0, tzinfo=DHAKA_TZ)
        ev = _make_transfer(
            seq=6,
            ts=ts,
            account_id="A-113",
            customer_id="C-113",
            amount=15_000,
            rail="NPSB",
            counterparty_id="X-771",
        )
        echo_facts = {
            "f.mins_since_sim_swap": 15,
            "counterparty.is_new": True,
            "f.out_count_10m": 0,
            "f.failed_logins_45m": 2,
        }
        resp = execute_money_pipeline(
            ev,
            state,
            _stub_facts(echo_facts),
            _stub_eval(
                decision="HOLD",
                reason_codes=["ACCOUNT_TAKEOVER"],
                matched_rules=["R-ATO-03"],
            ),
        )
        assert resp == {
            "decision": "HOLD",
            "reason_codes": ["ACCOUNT_TAKEOVER"],
            "matched_rules": ["R-ATO-03"],
            "actions": [],
            "balance_after": 65_000,
            "facts": echo_facts,
            "explanation": (
                "HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: "
                "f.mins_since_sim_swap=15, counterparty.is_new=true, "
                "f.out_count_10m=0, f.failed_logins_45m=2."
            ),
        }
        assert state.accounts["A-113"].available_balance == 65_000
        assert state.accounts["A-113"].reserved_balance == 15_000
        assert state.holds[6].status == "OPEN"

    def test_step5_hold_capacity_exceeded_downgrades_to_approve_preserving_matched_rules(
        self,
    ) -> None:
        state = _make_session(hold_capacity_per_hour=1)
        ts1 = datetime(2026, 12, 10, 23, 10, 0, tzinfo=DHAKA_TZ)
        ts2 = datetime(2026, 12, 10, 23, 20, 0, tzinfo=DHAKA_TZ)
        ts_next_hour = datetime(2026, 12, 11, 0, 5, 0, tzinfo=DHAKA_TZ)

        # First HOLD consumes the single slot for hour 23
        ev1 = _make_transfer(seq=2, ts=ts1, amount=10_000)
        resp1 = execute_money_pipeline(
            ev1,
            state,
            _stub_facts(),
            _stub_eval("HOLD", ["ACCOUNT_TAKEOVER"], ["R-HOLD-1"]),
        )
        assert resp1["decision"] == "HOLD"
        assert state.hourly_hold_counts["2026-12-10T23"] == 1
        assert state.accounts["A-101"].available_balance == 70_000
        assert state.accounts["A-101"].reserved_balance == 10_000

        # Second HOLD in same Dhaka hour -> downgraded to APPROVE with HOLD_CAPACITY_EXCEEDED
        # Using INTERNAL rail to verify receiver is immediately credited on downgraded APPROVE!
        ev2 = _make_transfer(
            seq=3, ts=ts2, amount=12_000, rail="INTERNAL", counterparty_id="A-202"
        )
        resp2 = execute_money_pipeline(
            ev2,
            state,
            _stub_facts(),
            _stub_eval("HOLD", ["MULE_ACTIVITY"], ["R-HOLD-2"]),
        )
        assert resp2["decision"] == "APPROVE"
        assert resp2["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert resp2["matched_rules"] == ["R-HOLD-2"]  # Preserved!
        assert resp2["actions"] == []
        assert resp2["balance_after"] == 58_000
        assert 3 not in state.holds
        assert state.hourly_hold_counts["2026-12-10T23"] == 1
        assert state.accounts["A-202"].available_balance == 37_000

        # Next Dhaka hour has fresh capacity -> HOLD succeeds again
        ev3 = _make_transfer(seq=4, ts=ts_next_hour, amount=5_000)
        resp3 = execute_money_pipeline(
            ev3,
            state,
            _stub_facts(),
            _stub_eval("HOLD", ["MULE_ACTIVITY"], ["R-HOLD-2"]),
        )
        assert resp3["decision"] == "HOLD"
        assert state.hourly_hold_counts["2026-12-11T00"] == 1
        assert 4 in state.holds

    def test_step6_freeze_only_on_decline_and_permanent_for_night(self) -> None:
        state = _make_session()
        ts1 = datetime(2026, 12, 10, 23, 10, 0, tzinfo=DHAKA_TZ)
        ts2 = datetime(2026, 12, 10, 23, 15, 0, tzinfo=DHAKA_TZ)
        ts3 = datetime(2026, 12, 10, 23, 20, 0, tzinfo=DHAKA_TZ)

        # Even if should_freeze=True, a non-DECLINE decision must NOT freeze
        ev1 = _make_transfer(seq=2, ts=ts1, amount=5_000)
        resp1 = execute_money_pipeline(
            ev1,
            state,
            _stub_facts(),
            _stub_eval("HOLD", ["ACCOUNT_TAKEOVER"], ["R-1"], should_freeze=True),
        )
        assert resp1["decision"] == "HOLD"
        assert resp1["actions"] == []
        assert state.accounts["A-101"].frozen is False

        # DECLINE with should_freeze=True freezes account and leaves balance unchanged
        ev2 = _make_transfer(seq=3, ts=ts2, amount=20_000)
        resp2 = execute_money_pipeline(
            ev2,
            state,
            _stub_facts(),
            _stub_eval("DECLINE", ["ACCOUNT_TAKEOVER"], ["R-ATO-02"], should_freeze=True),
        )
        assert resp2["decision"] == "DECLINE"
        assert resp2["actions"] == [{"type": "FREEZE", "account_id": "A-101"}]
        assert resp2["balance_after"] == 75_000
        assert state.accounts["A-101"].frozen is True

        # Subsequent outgoing transfer is declined at Step 2 (ACCOUNT_FROZEN)
        ev3 = _make_transfer(seq=4, ts=ts3, amount=1_000)
        resp3 = execute_money_pipeline(
            ev3,
            state,
            _stub_facts(),
            _stub_eval("APPROVE", ["NONE"], []),
        )
        assert resp3["decision"] == "DECLINE"
        assert resp3["reason_codes"] == ["ACCOUNT_FROZEN"]
        assert resp3["matched_rules"] == []
        assert "facts" not in resp3

    def test_step7_internal_transfer_approve_vs_hold(self) -> None:
        state = _make_session()
        ts1 = datetime(2026, 12, 10, 23, 10, 0, tzinfo=DHAKA_TZ)
        ts2 = datetime(2026, 12, 10, 23, 15, 0, tzinfo=DHAKA_TZ)

        # APPROVE on INTERNAL immediately credits A-202
        ev1 = _make_transfer(
            seq=2, ts=ts1, amount=10_000, rail="INTERNAL", counterparty_id="A-202"
        )
        resp1 = execute_money_pipeline(ev1, state, _stub_facts(), _stub_eval("APPROVE"))
        assert resp1["decision"] == "APPROVE"
        assert state.accounts["A-101"].available_balance == 70_000
        assert state.accounts["A-202"].available_balance == 35_000

        # HOLD on INTERNAL reserves A-101 funds but does NOT credit A-202 yet
        ev2 = _make_transfer(
            seq=3, ts=ts2, amount=15_000, rail="INTERNAL", counterparty_id="A-202"
        )
        resp2 = execute_money_pipeline(
            ev2, state, _stub_facts(), _stub_eval("HOLD", ["MULE_ACTIVITY"], ["R-MULE"])
        )
        assert resp2["decision"] == "HOLD"
        assert state.accounts["A-101"].available_balance == 55_000
        assert state.accounts["A-101"].reserved_balance == 15_000
        assert state.accounts["A-202"].available_balance == 35_000  # Unchanged!

    def test_format_explanation_default_and_null_values(self) -> None:
        exp = format_explanation(
            decision="APPROVE",
            matched_rules=[],
            reason_codes=["NONE"],
            echo_facts={"f.mins_since_sim_swap": None, "counterparty.is_new": False},
        )
        assert (
            exp
            == "APPROVE by default (NONE); facts: f.mins_since_sim_swap=null, counterparty.is_new=false."
        )


# ---------------------------------------------------------------------------
# 3. Analyst Verdict Resolution (PS §10.3, §10.4)
# ---------------------------------------------------------------------------


class TestAnalystVerdict:
    def test_fraud_releases_hold_without_refilling_hourly_capacity(self) -> None:
        state = _make_session(hold_capacity_per_hour=1)
        ts1 = datetime(2026, 12, 10, 23, 10, 0, tzinfo=DHAKA_TZ)
        ts2 = datetime(2026, 12, 10, 23, 15, 0, tzinfo=DHAKA_TZ)
        ts3 = datetime(2026, 12, 10, 23, 20, 0, tzinfo=DHAKA_TZ)

        ev_hold = _make_transfer(seq=5, ts=ts1, amount=20_000, counterparty_id="X-900")
        state.processed_events_by_seq[5] = ev_hold
        execute_money_pipeline(
            ev_hold,
            state,
            _stub_facts(),
            _stub_eval("HOLD", ["ACCOUNT_TAKEOVER"], ["R-1"]),
        )
        assert state.accounts["A-101"].available_balance == 60_000
        assert state.accounts["A-101"].reserved_balance == 20_000
        assert state.hourly_hold_counts["2026-12-10T23"] == 1

        # Analyst sends FRAUD verdict
        ev_verdict = _make_event(
            seq=6,
            event_type=EventType.ANALYST_VERDICT,
            ts=ts2,
            payload={"ref_seq": 5, "verdict": "FRAUD"},
        )
        ack = process_analyst_verdict(ev_verdict, state)
        assert ack == {
            "decision": "ACK",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
        }

        # Funds released back to available_balance
        assert state.accounts["A-101"].available_balance == 80_000
        assert state.accounts["A-101"].reserved_balance == 0
        assert state.holds[5].status == "RELEASED"
        assert state.holds[5].verdict_seq == 6
        # Confirmed fraud payee recorded
        assert "X-900" in state.confirmed_fraud_payees
        # Hourly capacity MUST NOT refill!
        assert state.hourly_hold_counts["2026-12-10T23"] == 1
        assert has_hold_capacity(state, ts3) is False

        # Another HOLD in the same hour is still downgraded to APPROVE
        ev_next = _make_transfer(seq=7, ts=ts3, amount=5_000)
        resp_next = execute_money_pipeline(
            ev_next,
            state,
            _stub_facts(),
            _stub_eval("HOLD", ["ACCOUNT_TAKEOVER"], ["R-1"]),
        )
        assert resp_next["decision"] == "APPROVE"
        assert resp_next["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]

    def test_legit_captures_hold_and_credits_internal_receiver(self) -> None:
        state = _make_session(
            accounts={
                "A-101": ("C-101", 80_000, False),
                "A-202": ("C-202", 25_000, True),  # Even if receiver is frozen!
            }
        )
        ts1 = datetime(2026, 12, 10, 23, 10, 0, tzinfo=DHAKA_TZ)
        ts2 = datetime(2026, 12, 10, 23, 25, 0, tzinfo=DHAKA_TZ)

        ev_hold = _make_transfer(
            seq=10, ts=ts1, amount=15_000, rail="INTERNAL", counterparty_id="A-202"
        )
        state.processed_events_by_seq[10] = ev_hold
        execute_money_pipeline(
            ev_hold,
            state,
            _stub_facts(),
            _stub_eval("HOLD", ["MULE_ACTIVITY"], ["R-MULE"]),
        )
        assert state.accounts["A-101"].available_balance == 65_000
        assert state.accounts["A-101"].reserved_balance == 15_000
        assert state.accounts["A-202"].available_balance == 25_000

        ev_verdict = _make_event(
            seq=11,
            event_type=EventType.ANALYST_VERDICT,
            ts=ts2,
            payload={"ref_seq": 10, "verdict": "LEGIT"},
        )
        ack = process_analyst_verdict(ev_verdict, state)
        assert ack["decision"] == "ACK"
        assert state.accounts["A-101"].available_balance == 65_000
        assert state.accounts["A-101"].reserved_balance == 0
        assert state.accounts["A-202"].available_balance == 40_000
        assert state.holds[10].status == "CAPTURED"
        assert state.holds[10].verdict_seq == 11
        assert "A-202" not in state.confirmed_fraud_payees

    @pytest.mark.parametrize("original_decision", ["APPROVE", "HOLD", "DECLINE"])
    def test_fraud_verdict_marks_confirmed_fraud_payee_regardless_of_original_decision(
        self, original_decision: str
    ) -> None:
        state = _make_session()
        ts1 = datetime(2026, 12, 10, 23, 10, 0, tzinfo=DHAKA_TZ)
        ts2 = datetime(2026, 12, 10, 23, 20, 0, tzinfo=DHAKA_TZ)

        ev_tx = _make_transfer(seq=5, ts=ts1, amount=10_000, counterparty_id="X-BAD")
        state.processed_events_by_seq[5] = ev_tx
        execute_money_pipeline(
            ev_tx,
            state,
            _stub_facts(),
            _stub_eval(original_decision, ["MULE_ACTIVITY"], ["R-1"]),
        )

        bal_before = state.accounts["A-101"].available_balance
        ev_verdict = _make_event(
            seq=6,
            event_type=EventType.ANALYST_VERDICT,
            ts=ts2,
            payload={"ref_seq": 5, "verdict": "FRAUD"},
        )
        process_analyst_verdict(ev_verdict, state)

        assert "X-BAD" in state.confirmed_fraud_payees
        if original_decision == "HOLD":
            assert state.accounts["A-101"].available_balance == bal_before + 10_000
        else:
            # No money effect when original decision was APPROVE or DECLINE
            assert state.accounts["A-101"].available_balance == bal_before

    def test_duplicate_verdict_is_idempotent(self) -> None:
        state = _make_session()
        ts1 = datetime(2026, 12, 10, 23, 10, 0, tzinfo=DHAKA_TZ)
        ts2 = datetime(2026, 12, 10, 23, 20, 0, tzinfo=DHAKA_TZ)
        ts3 = datetime(2026, 12, 10, 23, 25, 0, tzinfo=DHAKA_TZ)

        ev_hold = _make_transfer(
            seq=5, ts=ts1, amount=10_000, rail="INTERNAL", counterparty_id="A-202"
        )
        state.processed_events_by_seq[5] = ev_hold
        execute_money_pipeline(
            ev_hold,
            state,
            _stub_facts(),
            _stub_eval("HOLD", ["MULE_ACTIVITY"], ["R-1"]),
        )

        # First verdict: LEGIT -> captures and credits A-202 once
        v1 = _make_event(
            seq=6,
            event_type=EventType.ANALYST_VERDICT,
            ts=ts2,
            payload={"ref_seq": 5, "verdict": "LEGIT"},
        )
        process_analyst_verdict(v1, state)
        assert state.accounts["A-101"].available_balance == 70_000
        assert state.accounts["A-101"].reserved_balance == 0
        assert state.accounts["A-202"].available_balance == 35_000

        # Second verdict on same ref_seq (even with opposite verdict FRAUD): no money effect!
        v2 = _make_event(
            seq=7,
            event_type=EventType.ANALYST_VERDICT,
            ts=ts3,
            payload={"ref_seq": 5, "verdict": "FRAUD"},
        )
        ack2 = process_analyst_verdict(v2, state)
        assert ack2["decision"] == "ACK"
        assert state.accounts["A-101"].available_balance == 70_000
        assert state.accounts["A-101"].reserved_balance == 0
        assert state.accounts["A-202"].available_balance == 35_000
        assert state.holds[5].status == "CAPTURED"
        assert state.holds[5].verdict_seq == 6
        # Still learns confirmed_fraud_payees because FRAUD on a TRANSFER
        assert "A-202" in state.confirmed_fraud_payees

    def test_verdict_on_nonexistent_or_non_money_seq_has_no_effect(self) -> None:
        state = _make_session()
        ts = datetime(2026, 12, 10, 23, 10, 0, tzinfo=DHAKA_TZ)
        login_ev = _make_event(
            seq=2,
            event_type=EventType.LOGIN,
            ts=ts,
            payload={"customer": {"id": "C-101"}, "device_id": "D-1", "success": True},
        )
        state.processed_events_by_seq[2] = login_ev

        for ref_seq in (2, 999):
            v = _make_event(
                seq=10 + ref_seq,
                event_type=EventType.ANALYST_VERDICT,
                ts=ts,
                payload={"ref_seq": ref_seq, "verdict": "FRAUD"},
            )
            ack = process_analyst_verdict(v, state)
            assert ack == {
                "decision": "ACK",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
            }

        assert state.accounts["A-101"].available_balance == 80_000
        assert state.accounts["A-101"].reserved_balance == 0
        assert len(state.confirmed_fraud_payees) == 0
