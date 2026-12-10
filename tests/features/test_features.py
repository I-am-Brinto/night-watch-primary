"""Comprehensive unit tests for Night Watch built-in facts and temporal feature engine."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.features.builtins import compute_builtin_fact, extract_event_field
from app.features.feature_engine import (
    build_required_facts,
    compute_feature,
    record_event_in_history,
)
from app.features.keyword_registry import (
    BUILTIN_FACT_SPECS,
    EVENT_FIELD_SPECS,
    FEATURE_SPECS,
    KeywordSpec,
    get_keyword_spec,
)
from app.rules.ast_schema import (
    AllCondition,
    AnyCondition,
    CompiledRule,
    CompiledRuleset,
    LeafCondition,
    RuleOutcome,
    collect_referenced_facts,
)
from app.state.models import (
    AccountState,
    CanonicalEvent,
    EventType,
    SessionConfig,
    SessionState,
)

DHAKA_TZ = timezone(timedelta(hours=6))
NIGHT0_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "Night_Watch_Night_0.json"


def _parse_ts(ts_str: str) -> datetime:
    return datetime.fromisoformat(ts_str)


def _make_session(
    session_id: str = "S-TEST",
    night_start: str = "2026-12-10T22:30:00+06:00",
    night_end: str = "2026-12-11T04:00:00+06:00",
    accounts: list[tuple[str, str, int]] | None = None,
) -> SessionState:
    cfg = SessionConfig(
        night_start=_parse_ts(night_start),
        night_end=_parse_ts(night_end),
        hold_capacity_per_hour=5,
        gap_timeout_ms=1500,
    )
    state = SessionState(session_id=session_id, config=cfg)
    for acc_id, cust_id, bal in accounts or [("A-113", "C-113", 80000)]:
        state.accounts[acc_id] = AccountState(
            account_id=acc_id,
            customer_id=cust_id,
            opening_balance=bal,
            available_balance=bal,
        )
        state.customer_to_account[cust_id] = acc_id
    return state


def _make_event(
    seq: int,
    event_type: EventType | str,
    ts_str: str,
    payload_extra: dict[str, Any] | None = None,
    session_id: str = "S-TEST",
) -> CanonicalEvent:
    et = event_type if isinstance(event_type, EventType) else EventType(event_type)
    raw: dict[str, Any] = {
        "session_id": session_id,
        "seq": seq,
        "type": et.value,
        "ts": ts_str,
        "received_at": ts_str,
    }
    if payload_extra:
        raw.update(payload_extra)
    ts = _parse_ts(ts_str)
    return CanonicalEvent(
        session_id=session_id,
        seq=seq,
        type=et,
        ts=ts,
        ts_raw=ts_str,
        received_at=ts,
        received_at_raw=ts_str,
        raw_payload=raw,
        canonical_payload_json=json.dumps(raw, sort_keys=True),
    )


def _make_customer(
    cid: str = "C-113",
    segment: str = "SALARIED",
    age_band: str = "26-35",
    avg_monthly_out: int = 30000,
    home_geo: str = "Rajshahi",
    account_age_days: int = 1460,
    last_active_days: int = 1,
) -> dict[str, Any]:
    return {
        "id": cid,
        "segment": segment,
        "age_band": age_band,
        "avg_monthly_out": avg_monthly_out,
        "home_geo": home_geo,
        "account_age_days": account_age_days,
        "last_active_days": last_active_days,
    }


def _make_ruleset(rules: list[CompiledRule]) -> CompiledRuleset:
    return CompiledRuleset(
        version="R-TEST",
        default_decision="APPROVE",
        default_reason="NONE",
        rules=tuple(rules),
    )


# ---------------------------------------------------------------------------
# 1. Night 0 Exact Fact Verification
# ---------------------------------------------------------------------------
class TestNight0ExactFacts:
    def test_night0_seq6_exact_facts_and_echo_order(self) -> None:
        fixture = json.loads(NIGHT0_PATH.read_text(encoding="utf-8"))
        deliveries = fixture["deliveries"]

        # Build session from seq 1 SESSION_START
        start_ev = deliveries[0]["event"]
        cfg = start_ev["config"]
        state = _make_session(
            session_id=start_ev["session_id"],
            night_start=cfg["night_start"],
            night_end=cfg["night_end"],
            accounts=[
                (a["account_id"], a["customer_id"], a["balance"])
                for a in cfg["accounts"]
            ],
        )

        # Record seq 2 (LOGIN fail 22:40), seq 3 (LOGIN fail 23:03), seq 4 (SIM_SWAP 23:05)
        for d in deliveries[1:4]:
            ev_raw = d["event"]
            ce = CanonicalEvent(
                session_id=ev_raw["session_id"],
                seq=ev_raw["seq"],
                type=EventType(ev_raw["type"]),
                ts=_parse_ts(ev_raw["ts"]),
                ts_raw=ev_raw["ts"],
                received_at=_parse_ts(ev_raw["received_at"]),
                received_at_raw=ev_raw["received_at"],
                raw_payload=ev_raw,
                canonical_payload_json=json.dumps(ev_raw, sort_keys=True),
            )
            record_event_in_history(state, ce, "ACK", ["NONE"])

        # Build CompiledRuleset matching Night 0 seq 5 (R-ATO-02 + R-ATO-03)
        cond_ato_02 = AllCondition(
            (
                LeafCondition("f.mins_since_sim_swap", "lte", 60),
                LeafCondition("event.type", "eq", "TRANSFER"),
                LeafCondition("counterparty.is_new", "eq", True),
                AnyCondition(
                    (
                        LeafCondition("event.amount", "gte", 50000),
                        LeafCondition("f.out_count_10m", "gte", 1),
                    )
                ),
            )
        )
        cond_ato_03 = AllCondition(
            (
                LeafCondition("f.failed_logins_45m", "gte", 2),
                LeafCondition("f.mins_since_sim_swap", "lte", 60),
            )
        )
        ruleset = _make_ruleset(
            [
                CompiledRule(
                    id="R-ATO-02",
                    priority=10,
                    enabled=True,
                    text="R-ATO-02",
                    condition=cond_ato_02,
                    outcome=RuleOutcome("DECLINE", "ACCOUNT_TAKEOVER", freeze=True),
                    stop=True,
                    referenced_facts=collect_referenced_facts(cond_ato_02),
                ),
                CompiledRule(
                    id="R-ATO-03",
                    priority=20,
                    enabled=True,
                    text="R-ATO-03",
                    condition=cond_ato_03,
                    outcome=RuleOutcome("HOLD", "ACCOUNT_TAKEOVER", freeze=False),
                    stop=False,
                    referenced_facts=collect_referenced_facts(cond_ato_03),
                ),
            ]
        )

        # Evaluate seq 6 TRANSFER
        seq6_raw = deliveries[5]["event"]
        seq6_event = CanonicalEvent(
            session_id=seq6_raw["session_id"],
            seq=seq6_raw["seq"],
            type=EventType(seq6_raw["type"]),
            ts=_parse_ts(seq6_raw["ts"]),
            ts_raw=seq6_raw["ts"],
            received_at=_parse_ts(seq6_raw["received_at"]),
            received_at_raw=seq6_raw["received_at"],
            raw_payload=seq6_raw,
            canonical_payload_json=json.dumps(seq6_raw, sort_keys=True),
        )

        result = build_required_facts(seq6_event, state, ruleset)

        expected_facts = deliveries[5]["body"]["facts"]
        assert result.echo_facts == expected_facts
        assert list(result.echo_facts.keys()) == [
            "f.mins_since_sim_swap",
            "counterparty.is_new",
            "f.out_count_10m",
            "f.failed_logins_45m",
        ]
        # Strict types
        assert type(result.echo_facts["f.mins_since_sim_swap"]) is int
        assert type(result.echo_facts["counterparty.is_new"]) is bool
        assert type(result.echo_facts["f.out_count_10m"]) is int
        assert type(result.echo_facts["f.failed_logins_45m"]) is int

        # event.* present in all_values, NEVER in echo_facts
        assert result.all_values["event.type"] == "TRANSFER"
        assert result.all_values["event.amount"] == 15000
        assert "event.type" not in result.echo_facts
        assert "event.amount" not in result.echo_facts


# ---------------------------------------------------------------------------
# 2. Event Field Extraction & Built-in Facts
# ---------------------------------------------------------------------------
class TestBuiltinsAndEventFields:
    def test_extract_all_event_fields_without_coercion(self) -> None:
        ev = _make_event(
            1,
            EventType.CARD_TXN,
            "2026-12-10T23:00:00+06:00",
            {
                "amount": 1250,
                "rail": "NPSB",
                "device_id": "D-1",
                "geo": "Dhaka",
                "memo": "rent",
                "agent_id": "AG-1",
                "card_id": "CARD-9",
                "entry_mode": "ONLINE",
                "biller_category": "UTILITY",
                "account_id": "A-113",
                "customer": _make_customer(),
                "counterparty": {
                    "account_id": "X-1",
                    "bank": "BRAC",
                    "name": "Alice",
                    "first_seen": None,
                },
                "merchant": {
                    "id": "M-1",
                    "category": "ELECTRONICS",
                    "country": "BD",
                },
            },
        )
        assert extract_event_field("event.type", ev) == "CARD_TXN"
        assert extract_event_field("event.amount", ev) == 1250
        assert extract_event_field("event.rail", ev) == "NPSB"
        assert extract_event_field("event.device_id", ev) == "D-1"
        assert extract_event_field("event.geo", ev) == "Dhaka"
        assert extract_event_field("event.memo", ev) == "rent"
        assert extract_event_field("event.agent_id", ev) == "AG-1"
        assert extract_event_field("event.card_id", ev) == "CARD-9"
        assert extract_event_field("event.entry_mode", ev) == "ONLINE"
        assert extract_event_field("event.biller_category", ev) == "UTILITY"
        assert extract_event_field("event.account_id", ev) == "A-113"
        assert extract_event_field("customer.id", ev) == "C-113"
        assert extract_event_field("customer.segment", ev) == "SALARIED"
        assert extract_event_field("customer.age_band", ev) == "26-35"
        assert extract_event_field("customer.account_age_days", ev) == 1460
        assert extract_event_field("customer.last_active_days", ev) == 1
        assert extract_event_field("customer.avg_monthly_out", ev) == 30000
        assert extract_event_field("customer.home_geo", ev) == "Rajshahi"
        assert extract_event_field("counterparty.account_id", ev) == "X-1"
        assert extract_event_field("counterparty.bank", ev) == "BRAC"
        assert extract_event_field("counterparty.name", ev) == "Alice"
        assert extract_event_field("counterparty.first_seen", ev) is None
        assert extract_event_field("merchant.id", ev) == "M-1"
        assert extract_event_field("merchant.category", ev) == "ELECTRONICS"
        assert extract_event_field("merchant.country", ev) == "BD"

        # Absent fields return None
        bare = _make_event(2, EventType.LOGIN, "2026-12-10T23:01:00+06:00")
        for spec in EVENT_FIELD_SPECS:
            if spec.keyword == "event.type":
                assert extract_event_field(spec.keyword, bare) == "LOGIN"
            else:
                assert extract_event_field(spec.keyword, bare) is None

    def test_counterparty_is_new_and_confirmed_fraud(self) -> None:
        state = _make_session()
        tx1 = _make_event(
            2,
            EventType.TRANSFER,
            "2026-12-10T23:00:00+06:00",
            {
                "customer": _make_customer(),
                "account_id": "A-113",
                "amount": 5000,
                "counterparty": {"account_id": "X-1", "first_seen": None},
            },
        )
        # Never paid before, first_seen is None -> True
        assert compute_builtin_fact("counterparty.is_new", tx1, state) is True
        assert compute_builtin_fact("counterparty.confirmed_fraud", tx1, state) is False

        # If tx1 was DECLINED, payee is NOT added to known_payees_by_customer
        record_event_in_history(state, tx1, "DECLINE", ["ACCOUNT_TAKEOVER"])
        tx2 = _make_event(
            3,
            EventType.TRANSFER,
            "2026-12-10T23:05:00+06:00",
            {
                "customer": _make_customer(),
                "account_id": "A-113",
                "amount": 5000,
                "counterparty": {"account_id": "X-1", "first_seen": None},
            },
        )
        assert compute_builtin_fact("counterparty.is_new", tx2, state) is True

        # Once APPROVED, payee is known -> False on subsequent transfer
        record_event_in_history(state, tx2, "APPROVE", ["NONE"])
        tx3 = _make_event(
            4,
            EventType.TRANSFER,
            "2026-12-10T23:10:00+06:00",
            {
                "customer": _make_customer(),
                "account_id": "A-113",
                "amount": 5000,
                "counterparty": {"account_id": "X-1", "first_seen": None},
            },
        )
        assert compute_builtin_fact("counterparty.is_new", tx3, state) is False

        # Non-null first_seen -> False even for brand-new account_id
        tx4 = _make_event(
            5,
            EventType.TRANSFER,
            "2026-12-10T23:11:00+06:00",
            {
                "customer": _make_customer(),
                "account_id": "A-113",
                "amount": 5000,
                "counterparty": {"account_id": "X-999", "first_seen": "2025-05-01"},
            },
        )
        assert compute_builtin_fact("counterparty.is_new", tx4, state) is False

        # Confirmed fraud set
        state.confirmed_fraud_payees.add("X-999")
        assert compute_builtin_fact("counterparty.confirmed_fraud", tx4, state) is True

        # No counterparty -> None
        no_cp = _make_event(6, EventType.BILL_PAY, "2026-12-10T23:12:00+06:00")
        assert compute_builtin_fact("counterparty.is_new", no_cp, state) is None
        assert compute_builtin_fact("counterparty.confirmed_fraud", no_cp, state) is None

    def test_device_is_new(self) -> None:
        state = _make_session()
        ev = _make_event(
            2,
            EventType.TRANSFER,
            "2026-12-10T23:00:00+06:00",
            {"customer": _make_customer(), "device_id": "D-1"},
        )
        assert compute_builtin_fact("device.is_new", ev, state) is True

        # Failed login does NOT mark device as known
        failed_login = _make_event(
            3,
            EventType.LOGIN,
            "2026-12-10T23:01:00+06:00",
            {"customer": _make_customer(), "device_id": "D-1", "success": False},
        )
        record_event_in_history(state, failed_login, "ACK", ["NONE"])
        assert compute_builtin_fact("device.is_new", ev, state) is True

        # Successful login DOES mark device as known
        ok_login = _make_event(
            4,
            EventType.LOGIN,
            "2026-12-10T23:02:00+06:00",
            {"customer": _make_customer(), "device_id": "D-1", "success": True},
        )
        record_event_in_history(state, ok_login, "ACK", ["NONE"])
        assert compute_builtin_fact("device.is_new", ev, state) is False

        # DEVICE_CHANGE marks both old_device_id and new_device_id as known
        dc = _make_event(
            5,
            EventType.DEVICE_CHANGE,
            "2026-12-10T23:03:00+06:00",
            {
                "customer": _make_customer(),
                "old_device_id": "D-OLD",
                "new_device_id": "D-NEW",
            },
        )
        record_event_in_history(state, dc, "ACK", ["NONE"])
        ev_new = _make_event(
            6,
            EventType.TRANSFER,
            "2026-12-10T23:04:00+06:00",
            {"customer": _make_customer(), "device_id": "D-NEW"},
        )
        assert compute_builtin_fact("device.is_new", ev_new, state) is False

        # Missing device_id -> None
        no_dev = _make_event(
            7, EventType.TRANSFER, "2026-12-10T23:05:00+06:00", {"customer": _make_customer()}
        )
        assert compute_builtin_fact("device.is_new", no_dev, state) is None

    def test_geo_time_balance_ratios_and_merchant(self) -> None:
        state = _make_session(
            night_start="2026-12-10T22:30:00+06:00",
            night_end="2026-12-11T04:00:00+06:00",
            accounts=[("A-113", "C-113", 80000), ("A-ZERO", "C-ZERO", 0)],
        )

        # Case-sensitive geo + UTC timestamp conversion to Dhaka (+06:00)
        # 2026-12-10T17:30:00+00:00 == 2026-12-10T23:30:00+06:00 -> hour 23, is_night True
        ev_home = _make_event(
            2,
            EventType.CARD_TXN,
            "2026-12-10T17:30:00+00:00",
            {
                "account_id": "A-113",
                "amount": 15000,
                "geo": "Rajshahi",
                "customer": _make_customer(home_geo="Rajshahi", avg_monthly_out=30000),
                "merchant": {"id": "M-1", "country": "BD"},
            },
        )
        assert compute_builtin_fact("geo.is_home", ev_home, state) is True
        assert compute_builtin_fact("geo.mismatch", ev_home, state) is False
        assert compute_builtin_fact("tx.hour_dhaka", ev_home, state) == 23
        assert compute_builtin_fact("tx.is_night", ev_home, state) is True
        assert compute_builtin_fact("account.balance", ev_home, state) == 80000
        # Pure integer math: (15000 * 100) // 80000 == 18 (NOT 18.75)
        pct = compute_builtin_fact("tx.pct_of_balance", ev_home, state)
        assert pct == 18 and type(pct) is int
        # Pure integer math: 15000 // 30000 == 0
        mult = compute_builtin_fact("tx.multiple_of_avg_monthly_out", ev_home, state)
        assert mult == 0 and type(mult) is int
        assert compute_builtin_fact("merchant.is_foreign", ev_home, state) is False

        # Case mismatch ("rajshahi" != "Rajshahi"), foreign merchant, outside night window,
        # and midnight wraparound (18:15 UTC == 00:15 Dhaka)
        ev_foreign = _make_event(
            3,
            EventType.CARD_TXN,
            "2026-12-11T04:00:01+06:00",
            {
                "account_id": "A-113",
                "amount": 95000,
                "geo": "rajshahi",
                "customer": _make_customer(home_geo="Rajshahi", avg_monthly_out=30000),
                "merchant": {"id": "M-2", "country": "SG"},
            },
        )
        assert compute_builtin_fact("geo.is_home", ev_foreign, state) is False
        assert compute_builtin_fact("geo.mismatch", ev_foreign, state) is True
        assert compute_builtin_fact("tx.hour_dhaka", ev_foreign, state) == 4
        assert compute_builtin_fact("tx.is_night", ev_foreign, state) is False
        assert compute_builtin_fact("tx.multiple_of_avg_monthly_out", ev_foreign, state) == 3
        assert compute_builtin_fact("merchant.is_foreign", ev_foreign, state) is True

        # Zero balance / zero avg_monthly_out -> None (no ZeroDivisionError)
        ev_zero = _make_event(
            4,
            EventType.TRANSFER,
            "2026-12-10T18:15:00+00:00",
            {
                "account_id": "A-ZERO",
                "amount": 1000,
                "customer": _make_customer(cid="C-ZERO", avg_monthly_out=0),
            },
        )
        assert compute_builtin_fact("tx.hour_dhaka", ev_zero, state) == 0
        assert compute_builtin_fact("account.balance", ev_zero, state) == 0
        assert compute_builtin_fact("tx.pct_of_balance", ev_zero, state) is None
        assert compute_builtin_fact("tx.multiple_of_avg_monthly_out", ev_zero, state) is None
        assert compute_builtin_fact("geo.is_home", ev_zero, state) is None
        assert compute_builtin_fact("geo.mismatch", ev_zero, state) is None
        assert compute_builtin_fact("merchant.is_foreign", ev_zero, state) is None

    def test_all_registered_builtins_handled(self) -> None:
        state = _make_session()
        ev = _make_event(1, EventType.LOGIN, "2026-12-10T23:00:00+06:00")
        for spec in BUILTIN_FACT_SPECS:
            # Should never raise
            compute_builtin_fact(spec.keyword, ev, state)
        assert compute_builtin_fact("nonexistent.builtin", ev, state) is None


# ---------------------------------------------------------------------------
# 3. Temporal Window Boundaries, Grouping Isolation, Filters & Aggregations
# ---------------------------------------------------------------------------
class TestTemporalFeatures:
    def test_exact_inclusive_window_boundaries(self) -> None:
        """t - W is INCLUDED, t - W - 1s is EXCLUDED, t is INCLUDED, t + 1s is EXCLUDED."""
        state = _make_session()
        spec = get_keyword_spec("f.out_count_10m")
        assert spec is not None

        # Current event at 23:20:00 -> 10m window is [23:10:00, 23:20:00]
        ev_outside_before = _make_event(
            2,
            EventType.TRANSFER,
            "2026-12-10T23:09:59+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 100},
        )
        ev_exact_start = _make_event(
            3,
            EventType.MFS_CASHOUT,
            "2026-12-10T23:10:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 200},
        )
        ev_exact_end = _make_event(
            4,
            EventType.BILL_PAY,
            "2026-12-10T23:20:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 300},
        )
        ev_future = _make_event(
            5,
            EventType.CARD_TXN,
            "2026-12-10T23:20:01+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 400},
        )
        for e in (ev_outside_before, ev_exact_start, ev_exact_end, ev_future):
            record_event_in_history(state, e, "APPROVE", ["NONE"])

        current = _make_event(
            6,
            EventType.TRANSFER,
            "2026-12-10T23:20:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 500},
        )
        # Only seq 3 (23:10:00) and seq 4 (23:20:00) fall in [23:10:00, 23:20:00]
        assert compute_feature(spec, current, state) == 2

        sum_spec = get_keyword_spec("f.out_sum_10m")
        assert sum_spec is not None
        assert compute_feature(sum_spec, current, state) == 500

    def test_include_current_flag(self) -> None:
        state = _make_session()
        prev = _make_event(
            2,
            EventType.TRANSFER,
            "2026-12-10T23:15:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 1000},
        )
        record_event_in_history(state, prev, "APPROVE", ["NONE"])

        current = _make_event(
            3,
            EventType.TRANSFER,
            "2026-12-10T23:20:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 2500},
        )

        spec_excl = KeywordSpec(
            keyword="f.test_excl",
            category="feature",
            value_type="int",
            echo_in_facts=True,
            source_event_types=("TRANSFER",),
            grouping_key="account",
            window_minutes=10,
            aggregation="sum_amount",
            include_current=False,
            empty_behavior="zero",
        )
        spec_incl = KeywordSpec(
            keyword="f.test_incl",
            category="feature",
            value_type="int",
            echo_in_facts=True,
            source_event_types=("TRANSFER",),
            grouping_key="account",
            window_minutes=10,
            aggregation="sum_amount",
            include_current=True,
            empty_behavior="zero",
        )
        assert compute_feature(spec_excl, current, state) == 1000
        assert compute_feature(spec_incl, current, state) == 3500

    def test_grouping_isolation(self) -> None:
        state = _make_session(
            accounts=[("A-1", "C-1", 50000), ("A-2", "C-2", 50000)]
        )
        # Customer C-2 has SIM_SWAP, failed logins, and outgoing transfer
        record_event_in_history(
            state,
            _make_event(
                2, EventType.SIM_SWAP, "2026-12-10T23:05:00+06:00", {"customer": _make_customer("C-2")}
            ),
            "ACK",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                3,
                EventType.LOGIN,
                "2026-12-10T23:10:00+06:00",
                {"customer": _make_customer("C-2"), "success": False},
            ),
            "ACK",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                4,
                EventType.TRANSFER,
                "2026-12-10T23:15:00+06:00",
                {"account_id": "A-2", "customer": _make_customer("C-2"), "amount": 10000},
            ),
            "APPROVE",
            ["NONE"],
        )

        # Customer C-1 / Account A-1 sees none of C-2's events
        ev_c1 = _make_event(
            5,
            EventType.TRANSFER,
            "2026-12-10T23:20:00+06:00",
            {"account_id": "A-1", "customer": _make_customer("C-1"), "amount": 1000},
        )
        assert compute_feature(get_keyword_spec("f.mins_since_sim_swap"), ev_c1, state) is None  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.failed_logins_45m"), ev_c1, state) == 0  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.out_count_10m"), ev_c1, state) == 0  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.out_sum_10m"), ev_c1, state) == 0  # type: ignore[arg-type]

    def test_missing_vs_zero_empty_behavior(self) -> None:
        state = _make_session()
        ev = _make_event(
            2,
            EventType.TRANSFER,
            "2026-12-10T23:20:00+06:00",
            {
                "account_id": "A-113",
                "customer": _make_customer(),
                "device_id": "D-1",
                "card_id": "CARD-1",
                "counterparty": {"account_id": "X-1", "first_seen": None},
                "amount": 1000,
            },
        )
        for spec in FEATURE_SPECS:
            val = compute_feature(spec, ev, state)
            if spec.empty_behavior == "missing":
                assert val is None, f"{spec.keyword} should be None when empty"
            else:
                assert val == 0 and type(val) is int, f"{spec.keyword} should be int 0 when empty"

    def test_mins_since_latest_uses_latest_and_floors_minutes(self) -> None:
        state = _make_session()
        record_event_in_history(
            state,
            _make_event(
                2, EventType.SIM_SWAP, "2026-12-10T22:30:00+06:00", {"customer": _make_customer()}
            ),
            "ACK",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                3, EventType.SIM_SWAP, "2026-12-10T23:04:01+06:00", {"customer": _make_customer()}
            ),
            "ACK",
            ["NONE"],
        )
        ev = _make_event(
            4, EventType.TRANSFER, "2026-12-10T23:20:00+06:00", {"customer": _make_customer()}
        )
        # Delta from latest (23:04:01 to 23:20:00) = 15m 59s -> 15 minutes
        spec = get_keyword_spec("f.mins_since_sim_swap")
        assert spec is not None
        assert compute_feature(spec, ev, state) == 15

    def test_incoming_credits_internal_transfer_and_declined_events(self) -> None:
        state = _make_session(
            accounts=[("A-SRC", "C-SRC", 100000), ("A-DST", "C-DST", 10000)]
        )
        # 1. SALARY_CREDIT to A-DST
        record_event_in_history(
            state,
            _make_event(
                2,
                EventType.SALARY_CREDIT,
                "2026-12-10T23:00:00+06:00",
                {"account_id": "A-DST", "customer": _make_customer("C-DST"), "amount": 20000},
            ),
            "APPROVE",
            ["NONE"],
        )
        # 2. APPROVED INTERNAL transfer A-SRC -> A-DST
        record_event_in_history(
            state,
            _make_event(
                3,
                EventType.TRANSFER,
                "2026-12-10T23:10:00+06:00",
                {
                    "account_id": "A-SRC",
                    "customer": _make_customer("C-SRC"),
                    "rail": "INTERNAL",
                    "counterparty": {"account_id": "A-DST", "first_seen": None},
                    "amount": 15000,
                },
            ),
            "APPROVE",
            ["NONE"],
        )
        # 3. DECLINED INTERNAL transfer A-SRC -> A-DST (MUST NOT count as incoming credit to A-DST)
        record_event_in_history(
            state,
            _make_event(
                4,
                EventType.TRANSFER,
                "2026-12-10T23:12:00+06:00",
                {
                    "account_id": "A-SRC",
                    "customer": _make_customer("C-SRC"),
                    "rail": "INTERNAL",
                    "counterparty": {"account_id": "A-DST", "first_seen": None},
                    "amount": 99000,
                },
            ),
            "DECLINE",
            ["MULE_ACTIVITY"],
        )
        # 4. HELD INTERNAL transfer A-SRC -> A-DST (MUST NOT count as incoming credit to A-DST)
        record_event_in_history(
            state,
            _make_event(
                5,
                EventType.TRANSFER,
                "2026-12-10T23:14:00+06:00",
                {
                    "account_id": "A-SRC",
                    "customer": _make_customer("C-SRC"),
                    "rail": "INTERNAL",
                    "counterparty": {"account_id": "A-DST", "first_seen": None},
                    "amount": 5000,
                },
            ),
            "HOLD",
            ["MULE_ACTIVITY"],
        )

        # Now A-DST makes an outgoing transfer at 23:20:00
        ev_dst = _make_event(
            6,
            EventType.TRANSFER,
            "2026-12-10T23:20:00+06:00",
            {"account_id": "A-DST", "customer": _make_customer("C-DST"), "amount": 30000},
        )
        # A-DST received 20000 (SALARY_CREDIT) + 15000 (APPROVED INTERNAL) = 35000
        assert compute_feature(get_keyword_spec("f.in_sum_30m"), ev_dst, state) == 35000  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.in_count_30m"), ev_dst, state) == 2  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.mins_since_last_in"), ev_dst, state) == 10  # type: ignore[arg-type]
        # Crucial: INTERNAL transfers received by A-DST MUST NOT count as outgoing for A-DST!
        assert compute_feature(get_keyword_spec("f.out_count_10m"), ev_dst, state) == 0  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.out_count_60m"), ev_dst, state) == 0  # type: ignore[arg-type]

        # Meanwhile, A-SRC made 3 outgoing transfer attempts (seq 3, 4, 5) including declined/held
        ev_src = _make_event(
            7,
            EventType.TRANSFER,
            "2026-12-10T23:20:00+06:00",
            {"account_id": "A-SRC", "customer": _make_customer("C-SRC"), "amount": 1000},
        )
        assert compute_feature(get_keyword_spec("f.out_count_10m"), ev_src, state) == 3  # type: ignore[arg-type]

    def test_card_and_distinct_and_mfs_features(self) -> None:
        state = _make_session(
            accounts=[("A-1", "C-1", 50000), ("A-2", "C-2", 50000)]
        )
        # Card testing: 3 card txns on CARD-1 (amounts 100, 500, 501; merchants M-1, M-2, M-1)
        for seq, ts, amt, mid in [
            (2, "2026-12-10T23:12:00+06:00", 100, "M-1"),
            (3, "2026-12-10T23:14:00+06:00", 500, "M-2"),
            (4, "2026-12-10T23:16:00+06:00", 501, "M-1"),
        ]:
            record_event_in_history(
                state,
                _make_event(
                    seq,
                    EventType.CARD_TXN,
                    ts,
                    {
                        "account_id": "A-1",
                        "customer": _make_customer("C-1"),
                        "card_id": "CARD-1",
                        "amount": amt,
                        "merchant": {"id": mid, "country": "BD"},
                    },
                ),
                "APPROVE",
                ["NONE"],
            )

        ev_card = _make_event(
            5,
            EventType.CARD_TXN,
            "2026-12-10T23:20:00+06:00",
            {"account_id": "A-1", "customer": _make_customer("C-1"), "card_id": "CARD-1", "amount": 200},
        )
        assert compute_feature(get_keyword_spec("f.card_count_10m"), ev_card, state) == 3  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.card_small_count_10m"), ev_card, state) == 2  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.card_distinct_merchants_10m"), ev_card, state) == 2  # type: ignore[arg-type]

        # Distinct payees & distinct senders to payee & distinct accounts on device
        record_event_in_history(
            state,
            _make_event(
                6,
                EventType.TRANSFER,
                "2026-12-10T23:00:00+06:00",
                {
                    "account_id": "A-1",
                    "customer": _make_customer("C-1"),
                    "device_id": "D-SHARED",
                    "counterparty": {"account_id": "X-MULE", "first_seen": None},
                    "amount": 5000,
                },
            ),
            "APPROVE",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                7,
                EventType.TRANSFER,
                "2026-12-10T23:05:00+06:00",
                {
                    "account_id": "A-2",
                    "customer": _make_customer("C-2"),
                    "device_id": "D-SHARED",
                    "counterparty": {"account_id": "X-MULE", "first_seen": None},
                    "amount": 6000,
                },
            ),
            "APPROVE",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                8,
                EventType.MFS_CASHOUT,
                "2026-12-10T23:10:00+06:00",
                {
                    "account_id": "A-1",
                    "customer": _make_customer("C-1"),
                    "agent_id": "AG-9",
                    "amount": 4000,
                },
            ),
            "APPROVE",
            ["NONE"],
        )

        probe = _make_event(
            9,
            EventType.TRANSFER,
            "2026-12-10T23:20:00+06:00",
            {
                "account_id": "A-1",
                "customer": _make_customer("C-1"),
                "device_id": "D-SHARED",
                "counterparty": {"account_id": "X-MULE", "first_seen": None},
                "amount": 1000,
            },
        )
        assert compute_feature(get_keyword_spec("f.distinct_payees_60m"), probe, state) == 1  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.distinct_senders_to_payee_60m"), probe, state) == 2  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.distinct_accounts_on_device_60m"), probe, state) == 2  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.mfs_count_30m"), probe, state) == 1  # type: ignore[arg-type]
        assert compute_feature(get_keyword_spec("f.mfs_sum_60m"), probe, state) == 4000  # type: ignore[arg-type]

    def test_large_integer_sums_no_precision_loss(self) -> None:
        state = _make_session()
        big1 = 10**18 + 3
        big2 = 10**18 + 4
        record_event_in_history(
            state,
            _make_event(
                2,
                EventType.TRANSFER,
                "2026-12-10T23:15:00+06:00",
                {"account_id": "A-113", "customer": _make_customer(), "amount": big1},
            ),
            "APPROVE",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                3,
                EventType.TRANSFER,
                "2026-12-10T23:16:00+06:00",
                {"account_id": "A-113", "customer": _make_customer(), "amount": big2},
            ),
            "APPROVE",
            ["NONE"],
        )
        current = _make_event(
            4,
            EventType.TRANSFER,
            "2026-12-10T23:20:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 100},
        )
        total = compute_feature(get_keyword_spec("f.out_sum_10m"), current, state)  # type: ignore[arg-type]
        assert total == 2 * (10**18) + 7
        assert type(total) is int

    def test_disabled_rules_and_unknown_keywords_and_none_ruleset(self) -> None:
        state = _make_session()
        ev = _make_event(
            2,
            EventType.TRANSFER,
            "2026-12-10T23:20:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 5000},
        )

        # active_ruleset is None
        empty_res = build_required_facts(ev, state, None)
        assert empty_res.all_values == {}
        assert empty_res.echo_facts == {}

        # Mix of enabled rule, disabled rule, and unknown keyword
        enabled_cond = AllCondition(
            (
                LeafCondition("event.amount", "gte", 1000),
                LeafCondition("f.out_count_10m", "gte", 0),
                LeafCondition("f.unknown_keyword", "eq", 1),
            )
        )
        disabled_cond = LeafCondition("f.mins_since_sim_swap", "lte", 60)

        ruleset = _make_ruleset(
            [
                CompiledRule(
                    id="R-1",
                    priority=10,
                    enabled=True,
                    text="enabled",
                    condition=enabled_cond,
                    outcome=RuleOutcome("HOLD", "ACCOUNT_TAKEOVER"),
                    stop=False,
                    referenced_facts=collect_referenced_facts(enabled_cond),
                ),
                CompiledRule(
                    id="R-2",
                    priority=20,
                    enabled=False,
                    text="disabled",
                    condition=disabled_cond,
                    outcome=RuleOutcome("DECLINE", "ACCOUNT_TAKEOVER"),
                    stop=True,
                    referenced_facts=collect_referenced_facts(disabled_cond),
                ),
            ]
        )

        res = build_required_facts(ev, state, ruleset)
        assert res.all_values == {
            "event.amount": 5000,
            "f.out_count_10m": 0,
            "f.unknown_keyword": None,
        }
        # Only echoed fact from enabled rule; disabled rule's fact and event.* excluded
        assert res.echo_facts == {"f.out_count_10m": 0}
        assert "f.mins_since_sim_swap" not in res.all_values
        assert "f.mins_since_sim_swap" not in res.echo_facts
