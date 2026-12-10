import pytest

from fastapi.testclient import TestClient

import app.main as main
from app.session_manager import SessionManager


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(
        main,
        "session_manager",
        SessionManager(),
    )

    monkeypatch.setattr(
        main,
        "sequencers",
        {},
    )

    with TestClient(main.app) as test_client:
        yield test_client


TS = "2026-12-10T22:30:00+06:00"
END = "2026-12-11T04:00:00+06:00"


def start_event(session_id="S-1"):
    return {
        "session_id": session_id,
        "seq": 1,
        "type": "SESSION_START",
        "ts": TS,
        "received_at": TS,
        "config": {
            "night_start": TS,
            "night_end": END,
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [
                {
                    "account_id": "A-1",
                    "customer_id": "C-1",
                    "balance": 50000,
                }
            ],
            "rules": {},
        },
    }


def customer():
    return {
        "id": "C-1",
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 1,
        "avg_monthly_out": 30000,
        "home_geo": "Dhaka",
    }


def sim_swap(seq=2, session_id="S-1"):
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "SIM_SWAP",
        "ts": f"2026-12-10T22:{30 + seq:02d}:00+06:00",
        "received_at": f"2026-12-10T22:{30 + seq:02d}:01+06:00",
        "customer": customer(),
    }


def transfer(seq=2, account_id="A-1"):
    return {
        "session_id": "S-1",
        "seq": seq,
        "type": "TRANSFER",
        "ts": f"2026-12-10T22:{30 + seq:02d}:00+06:00",
        "received_at": f"2026-12-10T22:{30 + seq:02d}:01+06:00",
        "customer": customer(),
        "account_id": account_id,
        "amount": 100,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "EXTERNAL-1",
            "bank": "External Bank",
            "name": "Payee",
            "first_seen": None,
        },
    }


def test_health_endpoint(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_session_start_and_duplicate(client):
    event = start_event()

    first = client.post("/decide", json=event)
    second = client.post("/decide", json=event)

    assert first.status_code == 200
    assert first.json()["decision"] == "ACK"

    assert second.status_code == 200
    assert second.json() == first.json()


def test_session_start_payload_mismatch(client):
    event = start_event()

    assert client.post("/decide", json=event).status_code == 200

    changed = {
        **event,
        "config": {
            **event["config"],
            "gap_timeout_ms": 2000,
        },
    }

    response = client.post("/decide", json=changed)

    assert response.status_code == 409
    assert response.json()["error"] == "PAYLOAD_MISMATCH"


def test_unknown_session(client):
    response = client.post(
        "/decide",
        json=sim_swap(session_id="UNKNOWN"),
    )

    assert response.status_code == 400
    assert response.json()["error"] == "UNKNOWN_SESSION"


def test_unknown_account_does_not_consume_sequence(client):
    client.post("/decide", json=start_event())

    invalid = transfer(account_id="UNKNOWN")

    response = client.post("/decide", json=invalid)

    assert response.status_code == 400
    assert response.json()["error"] == "UNKNOWN_ACCOUNT"

    # Corrected event reuses the same sequence.
    valid = transfer(account_id="A-1")

    retry = client.post("/decide", json=valid)

    assert retry.status_code == 200
    assert retry.json()["decision"] == "ACK"


def test_customer_account_ownership(client):
    client.post("/decide", json=start_event())

    event = transfer()

    event["customer"] = {
        **customer(),
        "id": "C-OTHER",
    }

    response = client.post("/decide", json=event)

    assert response.status_code == 400
    assert response.json()["error"] == "INVALID_FIELD"


def test_session_isolation(client):
    first = start_event("S-1")
    second = start_event("S-2")

    assert client.post("/decide", json=first).status_code == 200
    assert client.post("/decide", json=second).status_code == 200

    state1 = main.session_manager.get("S-1")
    state2 = main.session_manager.get("S-2")

    state1.accounts["A-1"].available_balance = 100

    assert state2.accounts["A-1"].available_balance == 50000


def test_session_end_closes_night(client):
    client.post("/decide", json=start_event())

    event = {
        "session_id": "S-1",
        "seq": 2,
        "type": "SESSION_END",
        "ts": "2026-12-11T04:00:00+06:00",
        "received_at": "2026-12-11T04:00:01+06:00",
    }

    response = client.post("/decide", json=event)

    assert response.status_code == 200
    assert main.session_manager.get("S-1").ended is True

    later = sim_swap(seq=3)

    response = client.post("/decide", json=later)

    assert response.status_code == 400
    assert response.json()["error"] == "INVALID_FIELD"


def test_malformed_json(client):
    response = client.post(
        "/decide",
        content='{"session_id":',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 400
    assert response.json()["error"] == "MALFORMED_JSON"


def test_invalid_session_start_is_atomic(client):
    event = start_event()

    event["config"]["accounts"].append({
        "account_id": "A-2",
        "customer_id": "C-1",
        "balance": 70000,
    })

    response = client.post("/decide", json=event)

    assert response.status_code == 400
    assert response.json()["error"] == "INVALID_FIELD"

    assert main.session_manager.exists("S-1") is False
    assert "S-1" not in main.sequencers


def test_duplicate_account_id_rejected_by_api(client):
    event = start_event()

    event["config"]["accounts"].append({
        "account_id": "A-1",
        "customer_id": "C-2",
        "balance": 70000,
    })

    response = client.post("/decide", json=event)

    assert response.status_code == 400
    assert main.session_manager.exists("S-1") is False


def test_http_400_does_not_mutate_customer_or_session_state(client):
    response = client.post("/decide", json=start_event())
    assert response.status_code == 200

    state = main.session_manager.get("S-1")

    original_history = list(state.history)
    original_timestamp = state.last_event_ts
    original_profiles = dict(state.customer_profiles)

    invalid = sim_swap(seq=2)
    invalid["customer"] = {
        **customer(),
        "id": "C-UNKNOWN",
    }

    response = client.post("/decide", json=invalid)

    assert response.status_code == 400
    assert response.json()["error"] == "INVALID_FIELD"

    assert state.history == original_history
    assert state.last_event_ts == original_timestamp
    assert state.customer_profiles == original_profiles

    # Corrected event must be accepted with the same sequence.
    valid = sim_swap(seq=2)

    retry = client.post("/decide", json=valid)

    assert retry.status_code == 200
    assert len(state.history) == len(original_history) + 1
