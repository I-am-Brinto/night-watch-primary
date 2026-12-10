from datetime import datetime

from app.session_manager import SessionManager


TS = "2026-12-10T22:30:00+06:00"
END = "2026-12-11T04:00:00+06:00"


def start_event(session_id, account_id, customer_id, balance):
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
            "accounts": [{
                "account_id": account_id,
                "customer_id": customer_id,
                "balance": balance,
            }],
            "rules": {
                "version": "R-1",
                "default": {
                    "decision": "APPROVE",
                    "reason": "NONE",
                },
                "rules": [],
            },
        },
    }


def customer(customer_id):
    return {
        "id": customer_id,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 1,
        "avg_monthly_out": 30000,
        "home_geo": "Dhaka",
    }


def test_create_and_retrieve_sessions():
    manager = SessionManager()

    first = manager.create(
        start_event("S-1", "A-1", "C-1", 50000)
    )

    second = manager.create(
        start_event("S-2", "A-2", "C-2", 80000)
    )

    assert first is manager.get("S-1")
    assert second is manager.get("S-2")

    assert manager.count() == 2
    assert set(manager.session_ids()) == {"S-1", "S-2"}


def test_duplicate_session_creation_rejected():
    manager = SessionManager()

    event = start_event("S-1", "A-1", "C-1", 50000)

    assert manager.create(event) is not None
    assert manager.create(event) is None
    assert manager.count() == 1


def test_account_and_balance_isolation():
    manager = SessionManager()

    first = manager.create(
        start_event("S-1", "A-1", "C-1", 50000)
    )

    second = manager.create(
        start_event("S-2", "A-1", "C-2", 90000)
    )

    assert first.accounts["A-1"].available_balance == 50000
    assert second.accounts["A-1"].available_balance == 90000

    first.accounts["A-1"].available_balance = 10000

    assert second.accounts["A-1"].available_balance == 90000


def test_customer_account_ownership():
    manager = SessionManager()

    state = manager.create(
        start_event("S-1", "A-1", "C-1", 50000)
    )

    event = {
        "session_id": "S-1",
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:31:00+06:00",
        "received_at": "2026-12-10T22:31:01+06:00",
        "customer": customer("C-2"),
        "account_id": "A-1",
        "amount": 100,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "X-1",
            "bank": "Bank",
            "name": "Payee",
            "first_seen": None,
        },
    }

    assert state.validate_event_context(event) == "INVALID_FIELD"


def test_unknown_account():
    manager = SessionManager()

    state = manager.create(
        start_event("S-1", "A-1", "C-1", 50000)
    )

    event = {
        "session_id": "S-1",
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:31:00+06:00",
        "received_at": "2026-12-10T22:31:01+06:00",
        "customer": customer("C-1"),
        "account_id": "A-UNKNOWN",
        "amount": 100,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "X-1",
            "bank": "Bank",
            "name": "Payee",
            "first_seen": None,
        },
    }

    assert state.validate_event_context(event) == "UNKNOWN_ACCOUNT"


def test_internal_receiver_must_exist():
    manager = SessionManager()

    state = manager.create(
        start_event("S-1", "A-1", "C-1", 50000)
    )

    event = {
        "session_id": "S-1",
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:31:00+06:00",
        "received_at": "2026-12-10T22:31:01+06:00",
        "customer": customer("C-1"),
        "account_id": "A-1",
        "amount": 100,
        "rail": "INTERNAL",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "A-UNKNOWN",
            "bank": "Byte City Bank",
            "name": "Receiver",
            "first_seen": None,
        },
    }

    assert state.validate_event_context(event) == "UNKNOWN_ACCOUNT"


def test_event_timestamp_must_increase():
    manager = SessionManager()

    state = manager.create(
        start_event("S-1", "A-1", "C-1", 50000)
    )

    event = {
        "session_id": "S-1",
        "seq": 2,
        "type": "SIM_SWAP",
        "ts": TS,
        "received_at": TS,
        "customer": customer("C-1"),
    }

    assert state.validate_event_context(event) == "INVALID_FIELD"


def test_session_end_closes_session():
    manager = SessionManager()

    state = manager.create(
        start_event("S-1", "A-1", "C-1", 50000)
    )

    event = {
        "session_id": "S-1",
        "seq": 2,
        "type": "SESSION_END",
        "ts": "2026-12-11T04:00:00+06:00",
        "received_at": "2026-12-11T04:00:01+06:00",
    }

    assert state.validate_event_context(event) is None

    state.record_event(event)

    assert state.ended is True
    assert state.validate_event_context({
        **event,
        "seq": 3,
        "ts": "2026-12-11T04:00:00+06:00",
    }) == "INVALID_FIELD"


def test_history_and_ruleset_update():
    manager = SessionManager()

    state = manager.create(
        start_event("S-1", "A-1", "C-1", 50000)
    )

    event = {
        "session_id": "S-1",
        "seq": 2,
        "type": "RULES_UPDATE",
        "ts": "2026-12-10T22:31:00+06:00",
        "received_at": "2026-12-10T22:31:01+06:00",
        "rules": {"version": "R-2", "default": {}, "rules": []},
    }

    assert state.validate_event_context(event) is None

    state.record_event(event)

    assert state.active_ruleset["version"] == "R-2"
    assert len(state.history) == 1


def test_unknown_customer_rejected():
    manager = SessionManager()

    state = manager.create(
        start_event("S-1", "A-1", "C-1", 50000)
    )

    event = {
        "session_id": "S-1",
        "seq": 2,
        "type": "SIM_SWAP",
        "ts": "2026-12-10T22:31:00+06:00",
        "received_at": "2026-12-10T22:31:01+06:00",
        "customer": customer("C-UNKNOWN"),
    }

    assert state.validate_event_context(event) == "INVALID_FIELD"


def test_one_account_per_customer_enforced():
    manager = SessionManager()

    event = start_event("S-1", "A-1", "C-1", 50000)

    event["config"]["accounts"].append({
        "account_id": "A-2",
        "customer_id": "C-1",
        "balance": 70000,
    })

    try:
        manager.create(event)
        assert False, "Duplicate customer ownership should be rejected"
    except ValueError:
        pass

    assert manager.exists("S-1") is False
