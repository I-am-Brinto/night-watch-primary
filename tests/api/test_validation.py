"""Comprehensive unit tests for Night Watch API, request validation, and response builders."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.decide import router as decide_router
from app.api.health import router as health_router
from app.core.request_validation import validate_request_bytes, validate_request_dict
from app.core.response_builder import (
    build_ack_response,
    build_error_response,
    build_money_response,
)
from app.state.models import (
    CanonicalEvent,
    CompilationError,
    ConflictError,
    EventType,
    ValidationError,
)

TS = "2026-12-10T23:20:00+06:00"
RECEIVED_AT = "2026-12-10T23:20:03+06:00"


def _base_envelope(event_type: str, seq: int = 1) -> dict[str, Any]:
    return {
        "session_id": "S-001",
        "seq": seq,
        "ts": TS,
        "received_at": RECEIVED_AT,
        "type": event_type,
    }


def _valid_customer() -> dict[str, Any]:
    return {
        "id": "C-101",
        "segment": "SALARIED",
        "age_band": "26-35",
        "avg_monthly_out": 30000,
        "home_geo": "Rajshahi",
        "account_age_days": 365,
        "last_active_days": 1,
    }


def _valid_event(event_type: str) -> dict[str, Any]:
    evt = _base_envelope(event_type)
    if event_type == "SESSION_START":
        evt["config"] = {
            "night_start": "2026-12-10T22:30:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [
                {"account_id": "A-101", "customer_id": "C-101", "balance": 50000},
            ],
            "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
        }
    elif event_type == "SESSION_END":
        pass
    elif event_type == "RULES_UPDATE":
        evt["rules"] = {"version": "R-2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
    elif event_type == "ANALYST_VERDICT":
        evt["ref_seq"] = 6
        evt["verdict"] = "FRAUD"
    elif event_type == "LOGIN":
        evt["customer"] = _valid_customer()
        evt["device_id"] = "D-01"
        evt["geo"] = "Dhaka"
        evt["success"] = True
    elif event_type == "SIM_SWAP":
        evt["customer"] = _valid_customer()
    elif event_type == "DEVICE_CHANGE":
        evt["customer"] = _valid_customer()
        evt["old_device_id"] = "D-01"
        evt["new_device_id"] = "D-02"
    elif event_type == "PASSWORD_RESET":
        evt["customer"] = _valid_customer()
        evt["device_id"] = "D-02"
        evt["method"] = "OTP"
    elif event_type == "BENEFICIARY_ADD":
        evt["customer"] = _valid_customer()
        evt["beneficiary"] = {"account_id": "X-100", "bank": "BRAC Bank", "name": "Karim"}
    elif event_type == "SALARY_CREDIT":
        evt["customer"] = _valid_customer()
        evt["account_id"] = "A-101"
        evt["amount"] = 45000
        evt["source"] = "ACME_LTD"
    elif event_type == "REMITTANCE_IN":
        evt["customer"] = _valid_customer()
        evt["account_id"] = "A-101"
        evt["amount"] = 25000
        evt["source_country"] = "AE"
    elif event_type == "TRANSFER":
        evt["customer"] = _valid_customer()
        evt["account_id"] = "A-101"
        evt["amount"] = 15000
        evt["rail"] = "NPSB"
        evt["device_id"] = "D-01"
        evt["geo"] = "Dhaka"
        evt["counterparty"] = {
            "account_id": "X-771",
            "bank": "Eastern Bank",
            "name": "Rakib Traders",
            "first_seen": None,
        }
        evt["memo"] = "invest bonus"
    elif event_type == "MFS_CASHOUT":
        evt["customer"] = _valid_customer()
        evt["account_id"] = "A-101"
        evt["amount"] = 5000
        evt["agent_id"] = "AG-09"
        evt["geo"] = "Dhaka"
        evt["memo"] = "cashout"
    elif event_type == "CARD_TXN":
        evt["customer"] = _valid_customer()
        evt["account_id"] = "A-101"
        evt["amount"] = 1200
        evt["card_id"] = "CARD-99"
        evt["merchant"] = {"id": "M-1", "category": "GROCERY", "country": "BD"}
        evt["entry_mode"] = "POS"
    elif event_type == "BILL_PAY":
        evt["customer"] = _valid_customer()
        evt["account_id"] = "A-101"
        evt["amount"] = 800
        evt["biller_category"] = "ELECTRICITY"
    else:
        raise AssertionError(f"Unhandled event_type in test helper: {event_type}")
    return evt


# ---------------------------------------------------------------------------
# All 15 event types valid + Night 0 fixture
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("event_type", [e.value for e in EventType])
def test_all_15_event_types_valid(event_type: str) -> None:
    payload = _valid_event(event_type)
    raw = json.dumps(payload).encode("utf-8")
    canonical = validate_request_bytes(raw)
    assert canonical.type == EventType(event_type)
    assert canonical.session_id == "S-001"
    assert canonical.seq == 1
    assert canonical.ts_raw == TS
    assert canonical.received_at_raw == RECEIVED_AT
    assert canonical.canonical_payload_json == json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def test_night_0_fixture_all_deliveries_validate() -> None:
    fixture_path = Path(__file__).resolve().parents[1] / "fixtures" / "Night_Watch_Night_0.json"
    data = json.loads(fixture_path.read_text(encoding="utf-8"))
    for delivery in data["deliveries"]:
        evt = validate_request_dict(delivery["event"])
        assert evt.session_id == "S-014"


# ---------------------------------------------------------------------------
# MALFORMED_JSON
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw_body",
    [
        b"",
        b"{not valid json",
        b"\xff\xfe",
        b"[]",
        b"123",
        b'"hello"',
        b"null",
        b"true",
        b'{"seq": NaN}',
        b'{"seq": Infinity}',
    ],
)
def test_malformed_json(raw_body: bytes) -> None:
    with pytest.raises(ValidationError) as exc_info:
        validate_request_bytes(raw_body)
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "MALFORMED_JSON"


def test_validate_request_dict_non_dict() -> None:
    with pytest.raises(ValidationError) as exc_info:
        validate_request_dict(["not", "a", "dict"])
    assert exc_info.value.code == "MALFORMED_JSON"


# ---------------------------------------------------------------------------
# UNKNOWN_TYPE vs MISSING_FIELD vs INVALID_FIELD on `type`
# ---------------------------------------------------------------------------

def test_unknown_type() -> None:
    payload = _base_envelope("CRYPTO_SWAP")
    with pytest.raises(ValidationError) as exc_info:
        validate_request_dict(payload)
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "UNKNOWN_TYPE"


@pytest.mark.parametrize("bad_type", [None])
def test_missing_or_null_type(bad_type: Any) -> None:
    payload = _base_envelope("SESSION_END")
    payload["type"] = bad_type
    with pytest.raises(ValidationError) as exc_info:
        validate_request_dict(payload)
    assert exc_info.value.code == "MISSING_FIELD"

    del payload["type"]
    with pytest.raises(ValidationError) as exc_info:
        validate_request_dict(payload)
    assert exc_info.value.code == "MISSING_FIELD"


@pytest.mark.parametrize("bad_type", [123, True, ["LOGIN"], {"a": 1}])
def test_non_string_type_is_invalid_field(bad_type: Any) -> None:
    payload = _base_envelope("SESSION_END")
    payload["type"] = bad_type
    with pytest.raises(ValidationError) as exc_info:
        validate_request_dict(payload)
    assert exc_info.value.code == "INVALID_FIELD"


# ---------------------------------------------------------------------------
# MISSING_FIELD
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("field", ["session_id", "seq", "ts", "received_at", "type"])
def test_missing_envelope_fields(field: str) -> None:
    payload = _valid_event("SESSION_END")
    del payload[field]
    with pytest.raises(ValidationError) as exc_info:
        validate_request_dict(payload)
    assert exc_info.value.code == "MISSING_FIELD"

    payload = _valid_event("SESSION_END")
    payload[field] = None
    with pytest.raises(ValidationError) as exc_info:
        validate_request_dict(payload)
    assert exc_info.value.code == "MISSING_FIELD"


def test_counterparty_first_seen_key_required_but_null_allowed() -> None:
    # Value None -> valid
    payload = _valid_event("TRANSFER")
    payload["counterparty"]["first_seen"] = None
    assert validate_request_dict(payload).type == EventType.TRANSFER

    # Value valid YYYY-MM-DD -> valid
    payload["counterparty"]["first_seen"] = "2025-11-30"
    assert validate_request_dict(payload).type == EventType.TRANSFER

    # Key missing -> MISSING_FIELD
    del payload["counterparty"]["first_seen"]
    with pytest.raises(ValidationError) as exc_info:
        validate_request_dict(payload)
    assert exc_info.value.code == "MISSING_FIELD"


@pytest.mark.parametrize(
    "bad_date",
    ["2025-02-30", "2025-13-01", "2025/11/30", "2025-11-30T00:00:00+06:00", 20251130, True, ""],
)
def test_counterparty_first_seen_invalid_date(bad_date: Any) -> None:
    payload = _valid_event("TRANSFER")
    payload["counterparty"]["first_seen"] = bad_date
    with pytest.raises(ValidationError) as exc_info:
        validate_request_dict(payload)
    assert exc_info.value.code == "INVALID_FIELD"


def test_optional_memo_behavior() -> None:
    for event_type in ("TRANSFER", "MFS_CASHOUT"):
        # Omitted
        payload = _valid_event(event_type)
        del payload["memo"]
        assert validate_request_dict(payload).type == EventType(event_type)

        # Explicit null
        payload["memo"] = None
        assert validate_request_dict(payload).type == EventType(event_type)

        # Empty string
        payload["memo"] = ""
        assert validate_request_dict(payload).type == EventType(event_type)

        # Unicode / Bangla string
        payload["memo"] = "জরুরি টাকা পাঠালাম"
        evt = validate_request_dict(payload)
        assert "জরুরি" in evt.canonical_payload_json

        # Invalid type (int)
        payload["memo"] = 12345
        with pytest.raises(ValidationError) as exc_info:
            validate_request_dict(payload)
        assert exc_info.value.code == "INVALID_FIELD"


def test_missing_event_specific_fields() -> None:
    cases = [
        ("SESSION_START", ("config",)),
        ("SESSION_START", ("config", "night_start")),
        ("SESSION_START", ("config", "accounts")),
        ("SESSION_START", ("config", "rules")),
        ("RULES_UPDATE", ("rules",)),
        ("ANALYST_VERDICT", ("ref_seq",)),
        ("ANALYST_VERDICT", ("verdict",)),
        ("LOGIN", ("customer",)),
        ("LOGIN", ("customer", "home_geo")),
        ("LOGIN", ("success",)),
        ("DEVICE_CHANGE", ("old_device_id",)),
        ("PASSWORD_RESET", ("method",)),
        ("BENEFICIARY_ADD", ("beneficiary", "bank")),
        ("SALARY_CREDIT", ("source",)),
        ("REMITTANCE_IN", ("source_country",)),
        ("TRANSFER", ("rail",)),
        ("MFS_CASHOUT", ("agent_id",)),
        ("CARD_TXN", ("merchant", "category")),
        ("CARD_TXN", ("entry_mode",)),
        ("BILL_PAY", ("biller_category",)),
    ]
    for event_type, path in cases:
        payload = _valid_event(event_type)
        target = payload
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]
        with pytest.raises(ValidationError) as exc_info:
            validate_request_dict(payload)
        assert exc_info.value.code == "MISSING_FIELD", f"Expected MISSING_FIELD for {event_type}.{path}"


# ---------------------------------------------------------------------------
# INVALID_FIELD: strict bool vs int, bounds, enums, timestamps
# ---------------------------------------------------------------------------

def test_bool_rejected_as_int_everywhere() -> None:
    # seq
    p = _valid_event("SESSION_END")
    p["seq"] = True
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    # amount
    p = _valid_event("BILL_PAY")
    p["amount"] = True
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    # ref_seq
    p = _valid_event("ANALYST_VERDICT")
    p["ref_seq"] = True
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    # customer integer fields
    for field in ("avg_monthly_out", "account_age_days", "last_active_days"):
        p = _valid_event("SIM_SWAP")
        p["customer"][field] = False
        with pytest.raises(ValidationError) as exc:
            validate_request_dict(p)
        assert exc.value.code == "INVALID_FIELD"

    # session start integer fields
    for field in ("hold_capacity_per_hour", "gap_timeout_ms"):
        p = _valid_event("SESSION_START")
        p["config"][field] = True
        with pytest.raises(ValidationError) as exc:
            validate_request_dict(p)
        assert exc.value.code == "INVALID_FIELD"

    p = _valid_event("SESSION_START")
    p["config"]["accounts"][0]["balance"] = False
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"


def test_int_rejected_as_bool_for_login_success() -> None:
    p = _valid_event("LOGIN")
    p["success"] = 1
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"


def test_numeric_bounds() -> None:
    # seq <= 0
    for bad_seq in (0, -1, 1.5):
        p = _valid_event("SESSION_END")
        p["seq"] = bad_seq
        with pytest.raises(ValidationError) as exc:
            validate_request_dict(p)
        assert exc.value.code == "INVALID_FIELD"

    # amount <= 0
    for bad_amt in (0, -100, 10.5):
        p = _valid_event("TRANSFER")
        p["amount"] = bad_amt
        with pytest.raises(ValidationError) as exc:
            validate_request_dict(p)
        assert exc.value.code == "INVALID_FIELD"

    # ref_seq <= 0
    p = _valid_event("ANALYST_VERDICT")
    p["ref_seq"] = 0
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    # negative customer metrics
    for field in ("avg_monthly_out", "account_age_days", "last_active_days"):
        p = _valid_event("SIM_SWAP")
        p["customer"][field] = -1
        with pytest.raises(ValidationError) as exc:
            validate_request_dict(p)
        assert exc.value.code == "INVALID_FIELD"

    # negative session_start metrics
    p = _valid_event("SESSION_START")
    p["config"]["hold_capacity_per_hour"] = -1
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    p = _valid_event("SESSION_START")
    p["config"]["gap_timeout_ms"] = -10
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    p = _valid_event("SESSION_START")
    p["config"]["accounts"][0]["balance"] = -5
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"


def test_invalid_enums() -> None:
    # rail
    p = _valid_event("TRANSFER")
    p["rail"] = "SWIFT"
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    # entry_mode
    p = _valid_event("CARD_TXN")
    p["entry_mode"] = "ATM"
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    # verdict
    p = _valid_event("ANALYST_VERDICT")
    p["verdict"] = "UNKNOWN"
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    # segment
    p = _valid_event("SIM_SWAP")
    p["customer"]["segment"] = "VIP"
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    # age_band
    p = _valid_event("SIM_SWAP")
    p["customer"]["age_band"] = "18-30"
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"


@pytest.mark.parametrize(
    "bad_ts",
    [
        "2026-12-10T23:20:00Z",
        "2026-12-10T23:20:00+00:00",
        "2026-12-10T23:20:00-06:00",
        "2026-12-10T23:20:00.123+06:00",
        "2026-12-10 23:20:00+06:00",
        "2026-02-30T23:20:00+06:00",
        "2026-12-10T25:20:00+06:00",
        "not-a-timestamp",
        1733851200,
    ],
)
def test_malformed_timestamps(bad_ts: Any) -> None:
    p = _valid_event("SESSION_END")
    p["ts"] = bad_ts
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    p = _valid_event("SESSION_END")
    p["received_at"] = bad_ts
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"


def test_session_start_invalid_config_shapes() -> None:
    # night_end before night_start
    p = _valid_event("SESSION_START")
    p["config"]["night_end"] = "2026-12-10T22:00:00+06:00"
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    # accounts not a list
    p = _valid_event("SESSION_START")
    p["config"]["accounts"] = {"A-1": 100}
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    # rules not a dict
    p = _valid_event("SESSION_START")
    p["config"]["rules"] = []
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"

    # RULES_UPDATE rules not a dict
    p = _valid_event("RULES_UPDATE")
    p["rules"] = "not a dict"
    with pytest.raises(ValidationError) as exc:
        validate_request_dict(p)
    assert exc.value.code == "INVALID_FIELD"


# ---------------------------------------------------------------------------
# Unknown extra fields ignored + deterministic canonical JSON
# ---------------------------------------------------------------------------

def test_unknown_extra_fields_ignored_and_canonical_json_order_invariant() -> None:
    p1 = _valid_event("TRANSFER")
    p1["extra_top"] = {"nested": [1, 2, 3]}
    p1["customer"]["extra_cust"] = "ignored"
    p1["counterparty"]["extra_cp"] = True

    # Reconstruct same dict with reversed key insertion order
    p2 = {k: p1[k] for k in reversed(list(p1.keys()))}
    p2["customer"] = {k: p1["customer"][k] for k in reversed(list(p1["customer"].keys()))}
    p2["counterparty"] = {
        k: p1["counterparty"][k] for k in reversed(list(p1["counterparty"].keys()))
    }

    e1 = validate_request_dict(p1)
    e2 = validate_request_dict(p2)
    assert e1.canonical_payload_json == e2.canonical_payload_json


# ---------------------------------------------------------------------------
# Response builders
# ---------------------------------------------------------------------------

def test_response_builders() -> None:
    assert build_ack_response() == {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }

    no_facts = build_money_response(
        decision="DECLINE",
        reason_codes=["ACCOUNT_FROZEN"],
        matched_rules=[],
        actions=[],
        balance_after=50000,
        explanation="Account is frozen.",
        facts=None,
    )
    assert "facts" not in no_facts
    assert set(no_facts.keys()) == {
        "decision",
        "reason_codes",
        "matched_rules",
        "actions",
        "balance_after",
        "explanation",
    }

    with_facts = build_money_response(
        decision="HOLD",
        reason_codes=["ACCOUNT_TAKEOVER"],
        matched_rules=["R-ATO-03"],
        actions=[],
        balance_after=65000,
        explanation="HOLD by R-ATO-03.",
        facts={"f.mins_since_sim_swap": 15, "counterparty.is_new": True},
    )
    assert with_facts["facts"] == {"f.mins_since_sim_swap": 15, "counterparty.is_new": True}
    assert build_error_response("STALE_SEQ") == {"error": "STALE_SEQ"}


# ---------------------------------------------------------------------------
# FastAPI routes: /health and /decide
# ---------------------------------------------------------------------------

def _make_test_app(submit_fn: Any) -> FastAPI:
    app = FastAPI()
    app.state.submit_event = submit_fn
    app.include_router(health_router)
    app.include_router(decide_router)
    return app


def test_health_endpoint() -> None:
    async def _noop(event: CanonicalEvent) -> tuple[int, dict[str, Any]]:
        return 200, build_ack_response()

    client = TestClient(_make_test_app(_noop))
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_decide_endpoint_validation_and_delegation() -> None:
    received: list[CanonicalEvent] = []

    async def _handler(event: CanonicalEvent) -> tuple[int, dict[str, Any]]:
        received.append(event)
        return 200, build_ack_response()

    client = TestClient(_make_test_app(_handler))

    # 1. Malformed JSON -> 400, handler NOT called
    r = client.post("/decide", content=b"{bad", headers={"content-type": "application/json"})
    assert r.status_code == 400
    assert r.json() == {"error": "MALFORMED_JSON"}
    assert len(received) == 0

    # 2. Unknown type -> 400, handler NOT called
    r = client.post("/decide", json=_base_envelope("NOT_A_REAL_TYPE"))
    assert r.status_code == 400
    assert r.json() == {"error": "UNKNOWN_TYPE"}
    assert len(received) == 0

    # 3. Valid event -> delegated to submit_event
    r = client.post("/decide", json=_valid_event("SESSION_END"))
    assert r.status_code == 200
    assert r.json() == build_ack_response()
    assert len(received) == 1
    assert received[0].type == EventType.SESSION_END


def test_decide_endpoint_handles_conflict_and_compilation_errors() -> None:
    async def _raise_conflict(_event: CanonicalEvent) -> tuple[int, dict[str, Any]]:
        raise ConflictError("PAYLOAD_MISMATCH")

    client = TestClient(_make_test_app(_raise_conflict))
    r = client.post("/decide", json=_valid_event("SESSION_END"))
    assert r.status_code == 409
    assert r.json() == {"error": "PAYLOAD_MISMATCH"}

    async def _raise_compile(_event: CanonicalEvent) -> tuple[int, dict[str, Any]]:
        raise CompilationError("bad rule")

    client2 = TestClient(_make_test_app(_raise_compile))
    r2 = client2.post("/decide", json=_valid_event("RULES_UPDATE"))
    assert r2.status_code == 422
    assert r2.json() == {"error": "COMPILATION_FAILED"}
