"""Comprehensive unit tests for Night Watch built-in facts and temporal feature engine.

Synced with official Night_Watch_Rule_Language.pdf §1.5, §1.6, and §2 (pp. 5–6, 10–15).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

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


def _spec(kw: str) -> KeywordSpec:
    spec = get_keyword_spec(kw)
    assert spec is not None, f"Missing spec for {kw}"
    return spec


# ---------------------------------------------------------------------------
# 1. Night 0 Exact Fact Verification
# ---------------------------------------------------------------------------
class TestNight0ExactFacts:
    def test_night0_seq6_exact_facts_and_echo_order(self) -> None:
        fixture = json.loads(NIGHT0_PATH.read_text(encoding="utf-8"))
        deliveries = fixture["deliveries"]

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
        assert type(result.echo_facts["f.mins_since_sim_swap"]) is int
        assert type(result.echo_facts["counterparty.is_new"]) is bool
        assert type(result.echo_facts["f.out_count_10m"]) is int
        assert type(result.echo_facts["f.failed_logins_45m"]) is int

        assert result.all_values["event.type"] == "TRANSFER"
        assert result.all_values["event.amount"] == 15000
        assert "event.type" not in result.echo_facts
        assert "event.amount" not in result.echo_facts


# ---------------------------------------------------------------------------
# 2. Event Field Extraction (All 36 event.<path> fields)
# ---------------------------------------------------------------------------
class TestEventFieldExtraction:
    def test_extract_all_36_event_fields(self) -> None:
        assert len(EVENT_FIELD_SPECS) == 36

        ev = _make_event(
            1,
            EventType.TRANSFER,
            "2026-12-10T23:00:00+06:00",
            {
                "amount": 1250,
                "account_id": "A-113",
                "customer": _make_customer(),
                "geo": "Dhaka",
                "device_id": "D-1",
                "rail": "NPSB",
                "memo": "",  # Empty string MUST be present ("")
                "counterparty": {
                    "account_id": "X-1",
                    "bank": "BRAC",
                    "name": "Alice",
                    "first_seen": "2026-01-15",
                },
                "agent_id": "AG-1",
                "card_id": "CARD-9",
                "merchant": {
                    "id": "M-1",
                    "category": "ELECTRONICS",
                    "country": "BD",
                },
                "entry_mode": "ONLINE",
                "biller_category": "UTILITY",
                "source": "EMPLOYER",
                "source_country": "UK",
                "success": False,
                "old_device_id": "D-OLD",
                "new_device_id": "D-NEW",
                "method": "SMS_OTP",
                "beneficiary": {
                    "account_id": "B-1",
                    "bank": "DBBL",
                    "name": "Bob",
                },
                "ref_seq": 42,
                "verdict": "FRAUD",
            },
        )

        expected = {
            "event.type": "TRANSFER",
            "event.amount": 1250,
            "event.account_id": "A-113",
            "event.customer.id": "C-113",
            "event.customer.segment": "SALARIED",
            "event.customer.age_band": "26-35",
            "event.customer.account_age_days": 1460,
            "event.customer.last_active_days": 1,
            "event.customer.avg_monthly_out": 30000,
            "event.customer.home_geo": "Rajshahi",
            "event.geo": "Dhaka",
            "event.device_id": "D-1",
            "event.rail": "NPSB",
            "event.memo": "",
            "event.counterparty.account_id": "X-1",
            "event.counterparty.bank": "BRAC",
            "event.counterparty.name": "Alice",
            "event.counterparty.first_seen": "2026-01-15",
            "event.agent_id": "AG-1",
            "event.card_id": "CARD-9",
            "event.merchant.id": "M-1",
            "event.merchant.category": "ELECTRONICS",
            "event.merchant.country": "BD",
            "event.entry_mode": "ONLINE",
            "event.biller_category": "UTILITY",
            "event.source": "EMPLOYER",
            "event.source_country": "UK",
            "event.success": False,
            "event.old_device_id": "D-OLD",
            "event.new_device_id": "D-NEW",
            "event.method": "SMS_OTP",
            "event.beneficiary.account_id": "B-1",
            "event.beneficiary.bank": "DBBL",
            "event.beneficiary.name": "Bob",
            "event.ref_seq": 42,
            "event.verdict": "FRAUD",
        }
        assert set(expected.keys()) == {s.keyword for s in EVENT_FIELD_SPECS}
        for kw, exp_val in expected.items():
            val = extract_event_field(kw, ev)
            assert val == exp_val and type(val) is type(exp_val), f"Mismatch on {kw}"

    def test_extract_missing_null_and_array_intermediates(self) -> None:
        ev = _make_event(
            2,
            EventType.LOGIN,
            "2026-12-10T23:01:00+06:00",
            {
                "memo": None,
                "customer": ["not", "a", "dict"],
            },
        )
        assert extract_event_field("event.type", ev) == "LOGIN"
        assert extract_event_field("event.memo", ev) is None
        assert extract_event_field("event.customer.id", ev) is None
        assert extract_event_field("event.customer.0", ev) is None
        assert extract_event_field("customer.id", ev) is None  # missing event. prefix
        assert extract_event_field("event.", ev) is None


# ---------------------------------------------------------------------------
# 3. All 8 Official Built-In Facts (§1.5 & §2 p. 11)
# ---------------------------------------------------------------------------
class TestAllEightBuiltins:
    def test_registry_has_exactly_8_builtins(self) -> None:
        assert len(BUILTIN_FACT_SPECS) == 8

    def test_account_balance_money_out_only(self) -> None:
        state = _make_session(accounts=[("A-113", "C-113", 80000)])
        for et in (EventType.TRANSFER, EventType.MFS_CASHOUT, EventType.CARD_TXN, EventType.BILL_PAY):
            ev = _make_event(1, et, "2026-12-10T23:00:00+06:00", {"account_id": "A-113"})
            assert compute_builtin_fact("account.balance", ev, state) == 80000

        # Non-money-out events -> None
        for et in (EventType.SALARY_CREDIT, EventType.REMITTANCE_IN, EventType.LOGIN, EventType.SIM_SWAP):
            ev = _make_event(2, et, "2026-12-10T23:00:00+06:00", {"account_id": "A-113"})
            assert compute_builtin_fact("account.balance", ev, state) is None

        # Unknown account -> None
        ev_unk = _make_event(3, EventType.TRANSFER, "2026-12-10T23:00:00+06:00", {"account_id": "A-999"})
        assert compute_builtin_fact("account.balance", ev_unk, state) is None

    def test_txn_hour_money_out_only_dhaka_tz(self) -> None:
        state = _make_session()
        # 2026-12-10T17:30:00+00:00 == 2026-12-10T23:30:00+06:00 -> hour 23
        ev_utc = _make_event(1, EventType.TRANSFER, "2026-12-10T17:30:00+00:00")
        assert compute_builtin_fact("txn.hour", ev_utc, state) == 23

        # 2026-12-10T18:15:00+00:00 == 2026-12-11T00:15:00+06:00 -> hour 0
        ev_mid = _make_event(2, EventType.CARD_TXN, "2026-12-10T18:15:00+00:00")
        assert compute_builtin_fact("txn.hour", ev_mid, state) == 0

        # Non-money-out -> None
        ev_login = _make_event(3, EventType.LOGIN, "2026-12-10T23:00:00+06:00")
        assert compute_builtin_fact("txn.hour", ev_login, state) is None
        ev_sal = _make_event(4, EventType.SALARY_CREDIT, "2026-12-10T23:00:00+06:00")
        assert compute_builtin_fact("txn.hour", ev_sal, state) is None

    def test_txn_geo_is_home(self) -> None:
        state = _make_session()
        cust = _make_customer(home_geo="Rajshahi")

        # TRANSFER & MFS_CASHOUT with matching/non-matching geo
        ev_tr_home = _make_event(
            1, EventType.TRANSFER, "2026-12-10T23:00:00+06:00",
            {"geo": "Rajshahi", "customer": cust},
        )
        assert compute_builtin_fact("txn.geo_is_home", ev_tr_home, state) is True

        ev_mfs_away = _make_event(
            2, EventType.MFS_CASHOUT, "2026-12-10T23:01:00+06:00",
            {"geo": "Dhaka", "customer": cust},
        )
        assert compute_builtin_fact("txn.geo_is_home", ev_mfs_away, state) is False

        # Case-sensitive
        ev_case = _make_event(
            3, EventType.TRANSFER, "2026-12-10T23:02:00+06:00",
            {"geo": "rajshahi", "customer": cust},
        )
        assert compute_builtin_fact("txn.geo_is_home", ev_case, state) is False

        # Missing on CARD_TXN, BILL_PAY, LOGIN even if geo is present
        for et in (EventType.CARD_TXN, EventType.BILL_PAY, EventType.LOGIN):
            ev_other = _make_event(
                4, et, "2026-12-10T23:03:00+06:00",
                {"geo": "Rajshahi", "customer": cust},
            )
            assert compute_builtin_fact("txn.geo_is_home", ev_other, state) is None

        # Missing geo on TRANSFER -> None
        ev_no_geo = _make_event(
            5, EventType.TRANSFER, "2026-12-10T23:04:00+06:00",
            {"customer": cust},
        )
        assert compute_builtin_fact("txn.geo_is_home", ev_no_geo, state) is None

    def test_txn_amount_pct_of_monthly_avg(self) -> None:
        state = _make_session()
        # (15000 * 100) // 30000 == 50
        ev1 = _make_event(
            1, EventType.TRANSFER, "2026-12-10T23:00:00+06:00",
            {"amount": 15000, "customer": _make_customer(avg_monthly_out=30000)},
        )
        pct1 = compute_builtin_fact("txn.amount_pct_of_monthly_avg", ev1, state)
        assert pct1 == 50 and type(pct1) is int

        # Floor division: (1000 * 100) // 30000 == 3 (not 3.333)
        ev2 = _make_event(
            2, EventType.BILL_PAY, "2026-12-10T23:01:00+06:00",
            {"amount": 1000, "customer": _make_customer(avg_monthly_out=30000)},
        )
        assert compute_builtin_fact("txn.amount_pct_of_monthly_avg", ev2, state) == 3

        # avg_monthly_out == 0 -> max(1, 0) == 1 -> (500 * 100) // 1 == 50000
        ev_zero = _make_event(
            3, EventType.CARD_TXN, "2026-12-10T23:02:00+06:00",
            {"amount": 500, "customer": _make_customer(avg_monthly_out=0)},
        )
        assert compute_builtin_fact("txn.amount_pct_of_monthly_avg", ev_zero, state) == 50000

        # Non-money-out -> None
        ev_sal = _make_event(
            4, EventType.SALARY_CREDIT, "2026-12-10T23:03:00+06:00",
            {"amount": 50000, "customer": _make_customer(avg_monthly_out=30000)},
        )
        assert compute_builtin_fact("txn.amount_pct_of_monthly_avg", ev_sal, state) is None

    def test_counterparty_is_new_transfer_only(self) -> None:
        state = _make_session()
        tx_new = _make_event(
            1, EventType.TRANSFER, "2026-12-10T23:00:00+06:00",
            {"counterparty": {"account_id": "X-1", "first_seen": None}},
        )
        assert compute_builtin_fact("counterparty.is_new", tx_new, state) is True

        # Even if X-1 was paid before in this session, official §2 definition is strictly first_seen is None
        record_event_in_history(state, tx_new, "APPROVE", ["NONE"])
        tx_again = _make_event(
            2, EventType.TRANSFER, "2026-12-10T23:05:00+06:00",
            {"counterparty": {"account_id": "X-1", "first_seen": None}},
        )
        assert compute_builtin_fact("counterparty.is_new", tx_again, state) is True

        tx_known = _make_event(
            3, EventType.TRANSFER, "2026-12-10T23:06:00+06:00",
            {"counterparty": {"account_id": "X-2", "first_seen": "2025-05-01"}},
        )
        assert compute_builtin_fact("counterparty.is_new", tx_known, state) is False

        # Non-TRANSFER -> None (even if counterparty dict is somehow present)
        non_tr = _make_event(
            4, EventType.CARD_TXN, "2026-12-10T23:07:00+06:00",
            {"counterparty": {"account_id": "X-1", "first_seen": None}},
        )
        assert compute_builtin_fact("counterparty.is_new", non_tr, state) is None

    def test_counterparty_first_seen_days_dhaka_calendar(self) -> None:
        state = _make_session()
        # 2026-12-10T18:30:00+00:00 is 2026-12-11T00:30:00+06:00 (Dhaka date = 2026-12-11!)
        tx = _make_event(
            1, EventType.TRANSFER, "2026-12-10T18:30:00+00:00",
            {"counterparty": {"account_id": "X-1", "first_seen": "2026-12-01"}},
        )
        days = compute_builtin_fact("counterparty.first_seen_days", tx, state)
        assert days == 10 and type(days) is int

        # first_seen is None -> None
        tx_null = _make_event(
            2, EventType.TRANSFER, "2026-12-10T23:00:00+06:00",
            {"counterparty": {"account_id": "X-2", "first_seen": None}},
        )
        assert compute_builtin_fact("counterparty.first_seen_days", tx_null, state) is None

        # Non-TRANSFER -> None
        non_tr = _make_event(
            3, EventType.MFS_CASHOUT, "2026-12-10T23:00:00+06:00",
            {"counterparty": {"account_id": "X-1", "first_seen": "2026-12-01"}},
        )
        assert compute_builtin_fact("counterparty.first_seen_days", non_tr, state) is None

    def test_counterparty_confirmed_fraud_transfer_only(self) -> None:
        state = _make_session()
        state.confirmed_fraud_payees.add("X-BAD")

        tx_bad = _make_event(
            1, EventType.TRANSFER, "2026-12-10T23:00:00+06:00",
            {"counterparty": {"account_id": "X-BAD", "first_seen": None}},
        )
        assert compute_builtin_fact("counterparty.confirmed_fraud", tx_bad, state) is True

        tx_ok = _make_event(
            2, EventType.TRANSFER, "2026-12-10T23:01:00+06:00",
            {"counterparty": {"account_id": "X-GOOD", "first_seen": None}},
        )
        assert compute_builtin_fact("counterparty.confirmed_fraud", tx_ok, state) is False

        non_tr = _make_event(
            3, EventType.BILL_PAY, "2026-12-10T23:02:00+06:00",
            {"counterparty": {"account_id": "X-BAD"}},
        )
        assert compute_builtin_fact("counterparty.confirmed_fraud", non_tr, state) is None

    def test_counterparty_mins_since_beneficiary_add(self) -> None:
        state = _make_session(accounts=[("A-1", "C-1", 50000), ("A-2", "C-2", 50000)])

        # C-1 adds B-1 at 23:00:00
        record_event_in_history(
            state,
            _make_event(
                2, EventType.BENEFICIARY_ADD, "2026-12-10T23:00:00+06:00",
                {"customer": _make_customer("C-1"), "beneficiary": {"account_id": "B-1", "bank": "BRAC"}},
            ),
            "ACK",
            ["NONE"],
        )
        # C-1 adds B-1 again at 23:10:01 (latest!)
        record_event_in_history(
            state,
            _make_event(
                3, EventType.BENEFICIARY_ADD, "2026-12-10T23:10:01+06:00",
                {"customer": _make_customer("C-1"), "beneficiary": {"account_id": "B-1", "bank": "BRAC"}},
            ),
            "ACK",
            ["NONE"],
        )
        # C-2 adds B-1 at 23:19:00 (different customer — must NOT affect C-1)
        record_event_in_history(
            state,
            _make_event(
                4, EventType.BENEFICIARY_ADD, "2026-12-10T23:19:00+06:00",
                {"customer": _make_customer("C-2"), "beneficiary": {"account_id": "B-1", "bank": "BRAC"}},
            ),
            "ACK",
            ["NONE"],
        )

        # C-1 transfers to B-1 at 23:20:00 -> delta from 23:10:01 is 9m 59s -> 9
        tx_match = _make_event(
            5, EventType.TRANSFER, "2026-12-10T23:20:00+06:00",
            {
                "customer": _make_customer("C-1"),
                "account_id": "A-1",
                "counterparty": {"account_id": "B-1", "first_seen": None},
            },
        )
        mins = compute_builtin_fact("counterparty.mins_since_beneficiary_add", tx_match, state)
        assert mins == 9 and type(mins) is int

        # C-1 transfers to B-OTHER (never added) -> None
        tx_other = _make_event(
            6, EventType.TRANSFER, "2026-12-10T23:20:00+06:00",
            {
                "customer": _make_customer("C-1"),
                "account_id": "A-1",
                "counterparty": {"account_id": "B-OTHER", "first_seen": None},
            },
        )
        assert compute_builtin_fact("counterparty.mins_since_beneficiary_add", tx_other, state) is None

        # Non-TRANSFER -> None
        ev_non_tr = _make_event(
            7, EventType.MFS_CASHOUT, "2026-12-10T23:20:00+06:00",
            {
                "customer": _make_customer("C-1"),
                "counterparty": {"account_id": "B-1"},
            },
        )
        assert compute_builtin_fact("counterparty.mins_since_beneficiary_add", ev_non_tr, state) is None


# ---------------------------------------------------------------------------
# 4. Temporal Features (All 49 f.* features — §1.6 & §2 pp. 11–15)
# ---------------------------------------------------------------------------
class TestTemporalFeatures:
    def test_registry_has_exactly_49_features(self) -> None:
        assert len(FEATURE_SPECS) == 49

    def test_missing_grouping_key_always_returns_none(self) -> None:
        """§1.6 item 3: If current event has no value at grouping key, feature is None even if empty_behavior=='zero'."""
        state = _make_session()

        # TRANSFER has no card_id -> card-grouped features return None (NOT 0!)
        tr_no_card = _make_event(
            2, EventType.TRANSFER, "2026-12-10T23:20:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 1000},
        )
        assert compute_feature(_spec("f.card_count_10m"), tr_no_card, state) is None
        assert compute_feature(_spec("f.small_card_10m"), tr_no_card, state) is None
        assert compute_feature(_spec("f.card_max_120m"), tr_no_card, state) is None
        assert compute_feature(_spec("f.dev_big_60m"), tr_no_card, state) is None  # no device_id
        assert compute_feature(_spec("f.cp_senders_30m"), tr_no_card, state) is None  # no counterparty

        # CARD_TXN has no counterparty -> payee-grouped features (even include_current=True) return None
        card_ev = _make_event(
            3, EventType.CARD_TXN, "2026-12-10T23:20:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "card_id": "CARD-1", "amount": 50},
        )
        assert compute_feature(_spec("f.cp_senders_30m"), card_ev, state) is None
        assert compute_feature(_spec("f.senders_15m"), card_ev, state) is None
        assert compute_feature(_spec("f.senders_to_cp_60m"), card_ev, state) is None
        assert compute_feature(_spec("f.payers_60m"), card_ev, state) is None

        # LOGIN has no account_id -> account-grouped features return None
        login_ev = _make_event(
            4, EventType.LOGIN, "2026-12-10T23:20:00+06:00",
            {"customer": _make_customer(), "device_id": "D-1", "success": True},
        )
        assert compute_feature(_spec("f.out_count_10m"), login_ev, state) is None
        assert compute_feature(_spec("f.out_sum_30m_inc"), login_ev, state) is None

    def test_empty_behavior_all_49_features(self) -> None:
        """With empty history and all grouping keys present on a non-matching event type (SALARY_CREDIT),
        every feature returns its exact empty_behavior (0 or None)."""
        state = _make_session()
        ev = _make_event(
            2, EventType.SALARY_CREDIT, "2026-12-10T23:20:00+06:00",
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

    def test_exact_inclusive_window_boundaries(self) -> None:
        state = _make_session()
        # Current event at 23:20:00 -> 10m window is [23:10:00, 23:20:00]
        for seq, et, ts, amt in [
            (2, EventType.TRANSFER, "2026-12-10T23:09:59+06:00", 100),  # outside
            (3, EventType.MFS_CASHOUT, "2026-12-10T23:10:00+06:00", 200),  # exact start
            (4, EventType.BILL_PAY, "2026-12-10T23:20:00+06:00", 300),  # exact end
            (5, EventType.CARD_TXN, "2026-12-10T23:20:01+06:00", 400),  # future
        ]:
            record_event_in_history(
                state,
                _make_event(
                    seq, et, ts,
                    {"account_id": "A-113", "customer": _make_customer(), "amount": amt},
                ),
                "APPROVE",
                ["NONE"],
            )

        current = _make_event(
            6, EventType.TRANSFER, "2026-12-10T23:20:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 500},
        )
        assert compute_feature(_spec("f.out_count_10m"), current, state) == 2
        assert compute_feature(_spec("f.out_sum_15m"), current, state) == 600  # seq 2, 3, 4

    def test_all_6_include_current_features_vs_exclusive(self) -> None:
        state = _make_session(
            accounts=[("A-1", "C-1", 100000), ("A-2", "C-2", 100000)]
        )

        # 1. f.out_sum_30m_inc (include_current=True) vs f.out_sum_30m (include_current=False)
        record_event_in_history(
            state,
            _make_event(
                2, EventType.TRANSFER, "2026-12-10T23:00:00+06:00",
                {"account_id": "A-1", "customer": _make_customer("C-1"), "amount": 1000},
            ),
            "APPROVE",
            ["NONE"],
        )
        cur_tr = _make_event(
            3, EventType.TRANSFER, "2026-12-10T23:10:00+06:00",
            {
                "account_id": "A-1",
                "customer": _make_customer("C-1"),
                "amount": 2500,
                "counterparty": {"account_id": "X-MULE", "first_seen": None},
            },
        )
        assert compute_feature(_spec("f.out_sum_30m"), cur_tr, state) == 1000
        assert compute_feature(_spec("f.out_sum_30m_inc"), cur_tr, state) == 3500

        # 2. f.agents_90m (include_current=True, distinct agent_id on MFS_CASHOUT)
        record_event_in_history(
            state,
            _make_event(
                4, EventType.MFS_CASHOUT, "2026-12-10T23:05:00+06:00",
                {"account_id": "A-1", "customer": _make_customer("C-1"), "agent_id": "AG-1", "amount": 500},
            ),
            "APPROVE",
            ["NONE"],
        )
        cur_mfs = _make_event(
            5, EventType.MFS_CASHOUT, "2026-12-10T23:12:00+06:00",
            {"account_id": "A-1", "customer": _make_customer("C-1"), "agent_id": "AG-2", "amount": 600},
        )
        assert compute_feature(_spec("f.agents_90m"), cur_mfs, state) == 2

        # 3. f.card_max_120m (include_current=True) vs f.card_max_30m (include_current=False)
        record_event_in_history(
            state,
            _make_event(
                6, EventType.CARD_TXN, "2026-12-10T23:05:00+06:00",
                {"account_id": "A-1", "customer": _make_customer("C-1"), "card_id": "CARD-1", "amount": 400},
            ),
            "APPROVE",
            ["NONE"],
        )
        cur_card = _make_event(
            7, EventType.CARD_TXN, "2026-12-10T23:15:00+06:00",
            {"account_id": "A-1", "customer": _make_customer("C-1"), "card_id": "CARD-1", "amount": 900},
        )
        assert compute_feature(_spec("f.card_max_30m"), cur_card, state) == 400
        assert compute_feature(_spec("f.card_max_120m"), cur_card, state) == 900

        # 4. f.cp_senders_30m, f.senders_15m, f.senders_to_cp_60m (include_current=True) vs f.payers_60m (False)
        record_event_in_history(
            state,
            _make_event(
                8, EventType.TRANSFER, "2026-12-10T23:05:00+06:00",
                {
                    "account_id": "A-2",
                    "customer": _make_customer("C-2"),
                    "counterparty": {"account_id": "X-MULE", "first_seen": None},
                    "amount": 5000,
                },
            ),
            "APPROVE",
            ["NONE"],
        )
        cur_mule = _make_event(
            9, EventType.TRANSFER, "2026-12-10T23:15:00+06:00",
            {
                "account_id": "A-1",
                "customer": _make_customer("C-1"),
                "counterparty": {"account_id": "X-MULE", "first_seen": None},
                "amount": 3000,
            },
        )
        # Prior: A-2. Current: A-1 -> inclusive = 2, exclusive = 1
        assert compute_feature(_spec("f.cp_senders_30m"), cur_mule, state) == 2
        assert compute_feature(_spec("f.senders_15m"), cur_mule, state) == 2
        assert compute_feature(_spec("f.senders_to_cp_60m"), cur_mule, state) == 2
        assert compute_feature(_spec("f.payers_60m"), cur_mule, state) == 1

    def test_small_card_10m_and_dev_big_60m_and_out_new_sum_90m(self) -> None:
        state = _make_session()

        # Card amounts: 100 (counts), 50 (counts), 101 (does NOT count)
        for seq, amt in [(2, 100), (3, 50), (4, 101)]:
            record_event_in_history(
                state,
                _make_event(
                    seq, EventType.CARD_TXN, "2026-12-10T23:15:00+06:00",
                    {"account_id": "A-113", "customer": _make_customer(), "card_id": "CARD-1", "amount": amt},
                ),
                "APPROVE",
                ["NONE"],
            )
        cur_card = _make_event(
            5, EventType.CARD_TXN, "2026-12-10T23:20:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "card_id": "CARD-1", "amount": 20},
        )
        assert compute_feature(_spec("f.small_card_10m"), cur_card, state) == 2
        assert compute_feature(_spec("f.card_count_10m"), cur_card, state) == 3
        assert compute_feature(_spec("f.card_cnt_5m"), cur_card, state) == 3
        assert compute_feature(_spec("f.card_txn_15m"), cur_card, state) == 3
        assert compute_feature(_spec("f.card_30m"), cur_card, state) == 3

        # Device big transfers/cashouts (>= 10000): 9999 (no), 10000 (yes), 25000 MFS (yes), 50000 CARD (wrong type)
        for seq, et, amt, cp_first in [
            (6, EventType.TRANSFER, 9999, None),
            (7, EventType.TRANSFER, 10000, None),
            (8, EventType.TRANSFER, 15000, "2025-01-01"),
            (9, EventType.MFS_CASHOUT, 25000, None),
            (10, EventType.CARD_TXN, 50000, None),
        ]:
            extra: dict[str, Any] = {
                "account_id": "A-113",
                "customer": _make_customer(),
                "device_id": "D-BIG",
                "amount": amt,
            }
            if et == EventType.TRANSFER:
                extra["counterparty"] = {"account_id": f"X-{seq}", "first_seen": cp_first}
            record_event_in_history(
                state,
                _make_event(seq, et, "2026-12-10T23:10:00+06:00", extra),
                "APPROVE",
                ["NONE"],
            )

        probe = _make_event(
            11, EventType.TRANSFER, "2026-12-10T23:20:00+06:00",
            {
                "account_id": "A-113",
                "customer": _make_customer(),
                "device_id": "D-BIG",
                "amount": 1000,
            },
        )
        # seq 7 (10000), seq 8 (15000), seq 9 (25000 MFS) -> 3
        assert compute_feature(_spec("f.dev_big_60m"), probe, state) == 3
        # f.out_new_sum_90m: seq 6 (9999, first_seen=None) + seq 7 (10000, first_seen=None) = 19999
        assert compute_feature(_spec("f.out_new_sum_90m"), probe, state) == 19999
        # f.tr_max_60m: max of transfers (9999, 10000, 15000) = 15000
        assert compute_feature(_spec("f.tr_max_60m"), probe, state) == 15000
        # f.cash_max_45m: max of MFS_CASHOUT = 25000
        assert compute_feature(_spec("f.cash_max_45m"), probe, state) == 25000
        assert compute_feature(_spec("f.cashouts_10m"), probe, state) == 1
        assert compute_feature(_spec("f.cash_count_60m"), probe, state) == 1

    def test_last_memo_none_does_not_skip_to_older_and_empty_string_is_present(self) -> None:
        state = _make_session()
        # seq 2: TRANSFER with memo="rent"
        record_event_in_history(
            state,
            _make_event(
                2, EventType.TRANSFER, "2026-12-10T23:00:00+06:00",
                {"account_id": "A-113", "customer": _make_customer(), "memo": "rent", "amount": 5000},
            ),
            "APPROVE",
            ["NONE"],
        )
        probe1 = _make_event(
            3, EventType.TRANSFER, "2026-12-10T23:05:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 1000},
        )
        assert compute_feature(_spec("f.last_memo"), probe1, state) == "rent"
        assert compute_feature(_spec("f.last_out_memo"), probe1, state) == "rent"

        # seq 4: newer TRANSFER with memo=None -> f.last_memo MUST return None (NOT "rent"!)
        record_event_in_history(
            state,
            _make_event(
                4, EventType.TRANSFER, "2026-12-10T23:06:00+06:00",
                {"account_id": "A-113", "customer": _make_customer(), "memo": None, "amount": 2000},
            ),
            "APPROVE",
            ["NONE"],
        )
        probe2 = _make_event(
            5, EventType.TRANSFER, "2026-12-10T23:10:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 1000},
        )
        assert compute_feature(_spec("f.last_memo"), probe2, state) is None
        assert compute_feature(_spec("f.last_out_memo"), probe2, state) is None

        # seq 6: MFS_CASHOUT with memo="" -> f.last_out_memo returns "", f.last_memo stays None
        record_event_in_history(
            state,
            _make_event(
                6, EventType.MFS_CASHOUT, "2026-12-10T23:12:00+06:00",
                {"account_id": "A-113", "customer": _make_customer(), "memo": "", "amount": 1000},
            ),
            "APPROVE",
            ["NONE"],
        )
        probe3 = _make_event(
            7, EventType.TRANSFER, "2026-12-10T23:15:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 1000},
        )
        assert compute_feature(_spec("f.last_out_memo"), probe3, state) == ""
        assert compute_feature(_spec("f.last_memo"), probe3, state) is None

    def test_cust_amt_60m_skips_login_without_amount(self) -> None:
        state = _make_session()
        record_event_in_history(
            state,
            _make_event(
                2, EventType.LOGIN, "2026-12-10T23:00:00+06:00",
                {"customer": _make_customer(), "device_id": "D-1", "success": True},
            ),
            "ACK",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                3, EventType.TRANSFER, "2026-12-10T23:05:00+06:00",
                {"account_id": "A-113", "customer": _make_customer(), "amount": 12000},
            ),
            "APPROVE",
            ["NONE"],
        )
        probe = _make_event(
            4, EventType.TRANSFER, "2026-12-10T23:10:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 5000},
        )
        assert compute_feature(_spec("f.cust_amt_60m"), probe, state) == 12000

    def test_distinct_distinguishes_python_json_types(self) -> None:
        state = _make_session()
        # Inject 1, True, "1" into event.memo via a custom distinct spec to verify (type(v), v) keying
        for seq, val in [(2, 1), (3, True), (4, "1"), (5, 1), (6, None)]:
            record_event_in_history(
                state,
                _make_event(
                    seq, EventType.TRANSFER, "2026-12-10T23:05:00+06:00",
                    {"account_id": "A-113", "customer": _make_customer(), "memo": val, "amount": 100},
                ),
                "APPROVE",
                ["NONE"],
            )
        custom_spec = KeywordSpec(
            "f.test_distinct_types", "feature", "int", True,
            source_event_types=("TRANSFER",), grouping_key="account", window_minutes=60,
            aggregation="distinct", target_field="event.memo",
            include_current=False, empty_behavior="zero",
        )
        probe = _make_event(
            7, EventType.TRANSFER, "2026-12-10T23:10:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 100},
        )
        # 1 (int), True (bool), "1" (str) -> 3 distinct values; duplicate 1 and None skipped
        assert compute_feature(custom_spec, probe, state) == 3

    def test_login_device_reset_sim_swap_and_bill_features(self) -> None:
        state = _make_session(accounts=[("A-1", "C-1", 50000), ("A-2", "C-2", 50000)])

        record_event_in_history(
            state,
            _make_event(
                2, EventType.LOGIN, "2026-12-10T22:50:00+06:00",
                {"customer": _make_customer("C-1"), "device_id": "D-1", "success": False},
            ),
            "ACK",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                3, EventType.LOGIN, "2026-12-10T23:00:00+06:00",
                {"customer": _make_customer("C-1"), "device_id": "D-2", "success": True},
            ),
            "ACK",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                4, EventType.LOGIN, "2026-12-10T23:05:00+06:00",
                {"customer": _make_customer("C-2"), "device_id": "D-1", "success": False},
            ),
            "ACK",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                5, EventType.DEVICE_CHANGE, "2026-12-10T23:08:00+06:00",
                {"customer": _make_customer("C-1"), "old_device_id": "D-1", "new_device_id": "D-NEW"},
            ),
            "ACK",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                6, EventType.PASSWORD_RESET, "2026-12-10T23:10:00+06:00",
                {"customer": _make_customer("C-1"), "method": "EMAIL_LINK"},
            ),
            "ACK",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                7, EventType.SIM_SWAP, "2026-12-10T23:12:00+06:00",
                {"customer": _make_customer("C-1")},
            ),
            "ACK",
            ["NONE"],
        )
        record_event_in_history(
            state,
            _make_event(
                8, EventType.BILL_PAY, "2026-12-10T23:15:00+06:00",
                {"account_id": "A-1", "customer": _make_customer("C-1"), "amount": 800},
            ),
            "APPROVE",
            ["NONE"],
        )

        probe = _make_event(
            9, EventType.TRANSFER, "2026-12-10T23:20:00+06:00",
            {"account_id": "A-1", "customer": _make_customer("C-1"), "device_id": "D-1", "amount": 5000},
        )
        assert compute_feature(_spec("f.dev_fail_30m"), probe, state) == 2
        assert compute_feature(_spec("f.dev_people_60m"), probe, state) == 2
        assert compute_feature(_spec("f.devices_60m"), probe, state) == 2
        assert compute_feature(_spec("f.failed_25m"), probe, state) == 0  # 22:50 is 30m ago
        assert compute_feature(_spec("f.failed_logins_20m"), probe, state) == 0
        assert compute_feature(_spec("f.failed_logins_30m"), probe, state) == 1
        assert compute_feature(_spec("f.failed_logins_45m"), probe, state) == 1
        assert compute_feature(_spec("f.failed_logins_60m"), probe, state) == 1
        assert compute_feature(_spec("f.mins_since_fail"), probe, state) == 30
        assert compute_feature(_spec("f.mins_since_login"), probe, state) == 20
        assert compute_feature(_spec("f.mins_since_device_change"), probe, state) == 12
        assert compute_feature(_spec("f.new_device"), probe, state) == "D-NEW"
        assert compute_feature(_spec("f.mins_since_reset"), probe, state) == 10
        assert compute_feature(_spec("f.last_reset_method"), probe, state) == "EMAIL_LINK"
        assert compute_feature(_spec("f.mins_since_sim_swap"), probe, state) == 8
        assert compute_feature(_spec("f.mins_since_out"), probe, state) == 5
        assert compute_feature(_spec("f.bills_20m"), probe, state) == 1
        assert compute_feature(_spec("f.out_cnt_60m"), probe, state) == 1
        assert compute_feature(_spec("f.out_count_15m"), probe, state) == 1
        assert compute_feature(_spec("f.out_count_20m"), probe, state) == 1
        assert compute_feature(_spec("f.out_count_25m"), probe, state) == 1
        assert compute_feature(_spec("f.out_count_30m"), probe, state) == 1
        assert compute_feature(_spec("f.out_sum_60m"), probe, state) == 800
        assert compute_feature(_spec("f.out_sum_90m"), probe, state) == 800

    def test_internal_transfer_not_dual_indexed_on_receiver_account(self) -> None:
        state = _make_session(accounts=[("A-SRC", "C-SRC", 100000), ("A-DST", "C-DST", 10000)])
        record_event_in_history(
            state,
            _make_event(
                2, EventType.TRANSFER, "2026-12-10T23:10:00+06:00",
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
        assert "A-DST" not in state.events_by_account

        ev_dst = _make_event(
            3, EventType.TRANSFER, "2026-12-10T23:15:00+06:00",
            {"account_id": "A-DST", "customer": _make_customer("C-DST"), "amount": 5000},
        )
        assert compute_feature(_spec("f.out_count_10m"), ev_dst, state) == 0
        assert compute_feature(_spec("f.out_sum_30m"), ev_dst, state) == 0
        assert compute_feature(_spec("f.out_sum_30m_inc"), ev_dst, state) == 5000

    def test_large_integer_sums_no_precision_loss(self) -> None:
        state = _make_session()
        big1 = 10**18 + 3
        big2 = 10**18 + 4
        for seq, amt in [(2, big1), (3, big2)]:
            record_event_in_history(
                state,
                _make_event(
                    seq, EventType.TRANSFER, "2026-12-10T23:15:00+06:00",
                    {"account_id": "A-113", "customer": _make_customer(), "amount": amt},
                ),
                "APPROVE",
                ["NONE"],
            )
        current = _make_event(
            4, EventType.TRANSFER, "2026-12-10T23:20:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 100},
        )
        total = compute_feature(_spec("f.out_sum_15m"), current, state)
        assert total == 2 * (10**18) + 7
        assert type(total) is int

    def test_disabled_rules_unknown_keywords_and_none_ruleset(self) -> None:
        state = _make_session()
        ev = _make_event(
            2, EventType.TRANSFER, "2026-12-10T23:20:00+06:00",
            {"account_id": "A-113", "customer": _make_customer(), "amount": 5000},
        )

        empty_res = build_required_facts(ev, state, None)
        assert empty_res.all_values == {}
        assert empty_res.echo_facts == {}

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
        assert res.echo_facts == {"f.out_count_10m": 0}
        assert "f.mins_since_sim_swap" not in res.all_values
        assert "f.mins_since_sim_swap" not in res.echo_facts
