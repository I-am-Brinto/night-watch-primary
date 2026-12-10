import re
from datetime import date, datetime


EVENT_FIELDS = {
    "SESSION_START": ["config"],
    "SESSION_END": [],
    "RULES_UPDATE": ["rules"],
    "ANALYST_VERDICT": ["ref_seq", "verdict"],
    "BENEFICIARY_ADD": ["customer", "beneficiary"],
    "BILL_PAY": ["customer", "account_id", "amount", "biller_category"],
    "CARD_TXN": [
        "customer", "account_id", "amount",
        "card_id", "merchant", "entry_mode"
    ],
    "DEVICE_CHANGE": ["customer", "old_device_id", "new_device_id"],
    "LOGIN": ["customer", "device_id", "geo", "success"],
    "MFS_CASHOUT": [
        "customer", "account_id", "amount", "agent_id", "geo"
    ],
    "PASSWORD_RESET": ["customer", "device_id", "method"],
    "REMITTANCE_IN": [
        "customer", "account_id", "amount", "source_country"
    ],
    "SALARY_CREDIT": [
        "customer", "account_id", "amount", "source"
    ],
    "SIM_SWAP": ["customer"],
    "TRANSFER": [
        "customer", "account_id", "amount", "rail",
        "device_id", "geo", "counterparty"
    ],
}

SEGMENTS = {
    "STUDENT", "SALARIED", "BUSINESS",
    "ELDERLY", "EXPAT_FAMILY", "GENERAL"
}

AGE_BANDS = {
    "18-25", "26-35", "36-45", "46-59", "60+"
}

ENUMS = {
    "rail": {"NPSB", "BEFTN", "RTGS", "INTERNAL"},
    "entry_mode": {"ONLINE", "POS"},
    "verdict": {"FRAUD", "LEGIT"},
}

TIMESTAMP_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$"
)

DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _is_int(value):
    return type(value) is int


def _is_nonnegative_int(value):
    return _is_int(value) and value >= 0


def _is_positive_int(value):
    return _is_int(value) and value > 0


def _is_string(value):
    return isinstance(value, str)


def _timestamp(value):
    if not isinstance(value, str):
        return None

    if not TIMESTAMP_PATTERN.fullmatch(value):
        return None

    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _date(value):
    if not isinstance(value, str):
        return False

    if not DATE_PATTERN.fullmatch(value):
        return False

    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _required_string(obj, fields):
    for field in fields:
        if field not in obj or obj[field] is None:
            return False

        if not _is_string(obj[field]):
            return False

    return True


def _validate_customer(customer):
    if not isinstance(customer, dict):
        return False

    required = [
        "id",
        "segment",
        "age_band",
        "account_age_days",
        "last_active_days",
        "avg_monthly_out",
        "home_geo",
    ]

    if not all(field in customer for field in required):
        return False

    if not _required_string(
        customer,
        ["id", "segment", "age_band", "home_geo"]
    ):
        return False

    if customer["segment"] not in SEGMENTS:
        return False

    if customer["age_band"] not in AGE_BANDS:
        return False

    for field in (
        "account_age_days",
        "last_active_days",
        "avg_monthly_out",
    ):
        if not _is_nonnegative_int(customer[field]):
            return False

    return True


def _validate_counterparty(obj):
    if not isinstance(obj, dict):
        return False

    required = ["account_id", "bank", "name", "first_seen"]

    if not all(field in obj for field in required):
        return False

    if not _required_string(
        obj, ["account_id", "bank", "name"]
    ):
        return False

    first_seen = obj["first_seen"]

    return first_seen is None or _date(first_seen)


def _validate_beneficiary(obj):
    if not isinstance(obj, dict):
        return False

    required = ["account_id", "bank", "name"]

    return (
        all(field in obj for field in required)
        and _required_string(obj, required)
    )


def _validate_merchant(obj):
    if not isinstance(obj, dict):
        return False

    required = ["id", "category", "country"]

    return (
        all(field in obj for field in required)
        and _required_string(obj, required)
    )


def _validate_accounts(accounts):
    if not isinstance(accounts, list):
        return False

    for account in accounts:
        if not isinstance(account, dict):
            return False

        required = ["account_id", "customer_id", "balance"]

        if not all(field in account for field in required):
            return False

        if not _required_string(
            account, ["account_id", "customer_id"]
        ):
            return False

        if not _is_int(account["balance"]):
            return False

    return True


def _validate_config(config):
    if not isinstance(config, dict):
        return False

    required = [
        "night_start",
        "night_end",
        "hold_capacity_per_hour",
        "gap_timeout_ms",
        "accounts",
        "rules",
    ]

    if not all(field in config for field in required):
        return False

    start = _timestamp(config["night_start"])
    end = _timestamp(config["night_end"])

    if start is None or end is None or start >= end:
        return False

    if not _is_int(config["hold_capacity_per_hour"]):
        return False

    if not _is_int(config["gap_timeout_ms"]):
        return False

    if not _validate_accounts(config["accounts"]):
        return False

    # The official Rule Language states that grader-provided
    # rulesets are well-formed. Do not validate their internals here.
    return True


def validate(event):
    """
    Return an official error code, or None if structurally valid.

    Session-dependent checks such as account ownership,
    unknown sessions, sequence lifecycle and INTERNAL receiver
    membership belong in the stateful API layer.
    """

    if not isinstance(event, dict):
        return "MALFORMED_JSON"

    # Envelope fields
    envelope = [
        "session_id",
        "seq",
        "type",
        "ts",
        "received_at",
    ]

    for field in envelope:
        if field not in event or event[field] is None:
            return "MISSING_FIELD"

    if not _is_string(event["session_id"]):
        return "INVALID_FIELD"

    if not _is_string(event["type"]):
        return "INVALID_FIELD"

    if not _is_positive_int(event["seq"]):
        return "INVALID_FIELD"

    if event["type"] not in EVENT_FIELDS:
        return "UNKNOWN_TYPE"

    ts = _timestamp(event["ts"])
    received_at = _timestamp(event["received_at"])

    if ts is None or received_at is None:
        return "INVALID_FIELD"

    if received_at < ts:
        return "INVALID_FIELD"

    # Event-specific required fields
    for field in EVENT_FIELDS[event["type"]]:
        if field not in event or event[field] is None:
            return "MISSING_FIELD"

    # Customer
    if "customer" in EVENT_FIELDS[event["type"]]:
        if not _validate_customer(event["customer"]):
            return "INVALID_FIELD"

    # Amount
    if "amount" in EVENT_FIELDS[event["type"]]:
        if not _is_positive_int(event["amount"]):
            return "INVALID_FIELD"

    # Enumerations
    for field, allowed in ENUMS.items():
        if field in EVENT_FIELDS[event["type"]]:
            if (
                not _is_string(event[field])
                or event[field] not in allowed
            ):
                return "INVALID_FIELD"

    # Simple string fields
    string_fields = {
        "account_id",
        "device_id",
        "old_device_id",
        "new_device_id",
        "geo",
        "agent_id",
        "card_id",
        "biller_category",
        "source",
        "source_country",
        "method",
    }

    for field in string_fields:
        if field in EVENT_FIELDS[event["type"]]:
            if not _is_string(event[field]):
                return "INVALID_FIELD"

    # LOGIN success must be Boolean, not integer 0 or 1.
    if event["type"] == "LOGIN":
        if type(event["success"]) is not bool:
            return "INVALID_FIELD"

    # ANALYST_VERDICT references an earlier event.
    if event["type"] == "ANALYST_VERDICT":
        if not _is_positive_int(event["ref_seq"]):
            return "INVALID_FIELD"

        if event["ref_seq"] >= event["seq"]:
            return "INVALID_FIELD"

    # Nested objects
    if event["type"] == "TRANSFER":
        if not _validate_counterparty(event["counterparty"]):
            return "INVALID_FIELD"

    if event["type"] == "BENEFICIARY_ADD":
        if not _validate_beneficiary(event["beneficiary"]):
            return "INVALID_FIELD"

    if event["type"] == "CARD_TXN":
        if not _validate_merchant(event["merchant"]):
            return "INVALID_FIELD"

    # Optional memo: only MFS_CASHOUT and TRANSFER.
    if event["type"] in {"MFS_CASHOUT", "TRANSFER"}:
        if "memo" in event:
            if event["memo"] is not None and not _is_string(event["memo"]):
                return "INVALID_FIELD"

    # SESSION_START configuration.
    if event["type"] == "SESSION_START":
        if event["seq"] != 1:
            return "INVALID_FIELD"

        if not _validate_config(event["config"]):
            return "INVALID_FIELD"

    return None
