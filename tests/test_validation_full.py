from app.validation import validate


TS = "2026-12-10T20:00:00+06:00"


def envelope(event_type, **fields):
    return {
        "session_id": "S-TEST",
        "seq": 1,
        "type": event_type,
        "ts": TS,
        "received_at": TS,
        **fields,
    }


def customer():
    return {
        "id": "C-001",
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 1,
        "avg_monthly_out": 30000,
        "home_geo": "Dhaka",
    }


def test_all_15_event_types_have_valid_schemas():
    events = [
        envelope("SESSION_END"),
        envelope("SESSION_START", config={
            "night_start": TS,
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [{
                "account_id": "A-001",
                "customer_id": "C-001",
                "balance": 50000,
            }],
            "rules": {},
        }),
        envelope("RULES_UPDATE", rules={}),
        envelope("ANALYST_VERDICT", seq=2, ref_seq=1, verdict="FRAUD"),
        envelope("BENEFICIARY_ADD", customer=customer(),
                 beneficiary={
                     "account_id": "X-001",
                     "bank": "Bank",
                     "name": "Payee",
                 }),
        envelope("BILL_PAY", customer=customer(),
                 account_id="A-001", amount=100,
                 biller_category="ELECTRICITY"),
        envelope("CARD_TXN", customer=customer(),
                 account_id="A-001", amount=100,
                 card_id="CARD-1",
                 merchant={
                     "id": "M-1",
                     "category": "GROCERY",
                     "country": "BD",
                 },
                 entry_mode="POS"),
        envelope("DEVICE_CHANGE", customer=customer(),
                 old_device_id="D-1", new_device_id="D-2"),
        envelope("LOGIN", customer=customer(),
                 device_id="D-1", geo="Dhaka", success=False),
        envelope("MFS_CASHOUT", customer=customer(),
                 account_id="A-001", amount=100,
                 agent_id="AG-1", geo="Dhaka"),
        envelope("PASSWORD_RESET", customer=customer(),
                 device_id="D-1", method="SMS_OTP"),
        envelope("REMITTANCE_IN", customer=customer(),
                 account_id="A-001", amount=100,
                 source_country="Malaysia"),
        envelope("SALARY_CREDIT", customer=customer(),
                 account_id="A-001", amount=100,
                 source="Employer"),
        envelope("SIM_SWAP", customer=customer()),
        envelope("TRANSFER", customer=customer(),
                 account_id="A-001", amount=100,
                 rail="NPSB", device_id="D-1", geo="Dhaka",
                 counterparty={
                     "account_id": "X-001",
                     "bank": "Bank",
                     "name": "Payee",
                     "first_seen": None,
                 }),
    ]

    for event in events:
        assert validate(event) is None, event["type"]


def test_customer_boolean_integer_rejected():
    event = envelope("SIM_SWAP", customer=customer())
    event["customer"]["account_age_days"] = True

    assert validate(event) == "INVALID_FIELD"


def test_login_success_requires_boolean():
    event = envelope(
        "LOGIN", customer=customer(),
        device_id="D-1", geo="Dhaka", success=1
    )

    assert validate(event) == "INVALID_FIELD"


def test_timestamp_received_at_cannot_precede_event():
    event = envelope("SESSION_END")
    event["received_at"] = "2026-12-10T19:59:59+06:00"

    assert validate(event) == "INVALID_FIELD"


def test_counterparty_first_seen_date():
    event = envelope(
        "TRANSFER", customer=customer(),
        account_id="A-001", amount=100,
        rail="NPSB", device_id="D-1", geo="Dhaka",
        counterparty={
            "account_id": "X-001",
            "bank": "Bank",
            "name": "Payee",
            "first_seen": "2026-12-10",
        }
    )

    assert validate(event) is None

    event["counterparty"]["first_seen"] = "2026-13-45"

    assert validate(event) == "INVALID_FIELD"


def test_session_start_sequence_must_be_one():
    event = envelope("SESSION_START", seq=2, config={})

    assert validate(event) == "INVALID_FIELD"


def test_unknown_extra_fields_are_ignored():
    event = envelope(
        "SIM_SWAP",
        customer=customer(),
        extra_field="allowed"
    )

    assert validate(event) is None


def test_missing_nested_customer_field():
    profile = customer()
    del profile["home_geo"]

    event = envelope("SIM_SWAP", customer=profile)

    assert validate(event) == "INVALID_FIELD"


def test_optional_memo():
    event = envelope(
        "MFS_CASHOUT", customer=customer(),
        account_id="A-001", amount=100,
        agent_id="AG-1", geo="Dhaka",
        memo=None
    )

    assert validate(event) is None

    event["memo"] = 123

    assert validate(event) == "INVALID_FIELD"
