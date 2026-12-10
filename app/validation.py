import re
from datetime import datetime

FIELDS = {
    "SESSION_START": ["config"],
    "SESSION_END": [],
    "RULES_UPDATE": ["rules"],
    "ANALYST_VERDICT": ["ref_seq", "verdict"],
    "BENEFICIARY_ADD": ["customer", "beneficiary"],
    "BILL_PAY": ["customer", "account_id", "amount", "biller_category"],
    "CARD_TXN": ["customer", "account_id", "amount", "card_id", "merchant", "entry_mode"],
    "DEVICE_CHANGE": ["customer", "old_device_id", "new_device_id"],
    "LOGIN": ["customer", "device_id", "geo", "success"],
    "MFS_CASHOUT": ["customer", "account_id", "amount", "agent_id", "geo"],
    "PASSWORD_RESET": ["customer", "device_id", "method"],
    "REMITTANCE_IN": ["customer", "account_id", "amount", "source_country"],
    "SALARY_CREDIT": ["customer", "account_id", "amount", "source"],
    "SIM_SWAP": ["customer"],
    "TRANSFER": ["customer", "account_id", "amount", "rail", "device_id", "geo", "counterparty"],
}
ENUMS = {
    "rail": {"NPSB", "BEFTN", "RTGS", "INTERNAL"},
    "entry_mode": {"ONLINE", "POS"},
    "verdict": {"FRAUD", "LEGIT"},
}
TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+06:00")


def _positive_int(value):
    return type(value) is int and value > 0


def validate(event):
    """Return an error code, or None when the event is acceptable."""
    for name in ("session_id", "seq", "type", "ts", "received_at"):
        if event.get(name) is None:
            return "MISSING_FIELD"
    if not all(isinstance(event[n], str) for n in ("session_id", "type", "ts", "received_at")):
        return "INVALID_FIELD"
    if not _positive_int(event["seq"]):
        return "INVALID_FIELD"
    if event["type"] not in FIELDS:
        return "UNKNOWN_TYPE"
    try:
        if not TS.fullmatch(event["ts"]):
            return "INVALID_FIELD"
        datetime.fromisoformat(event["ts"])
        datetime.fromisoformat(event["received_at"])
    except ValueError:
        return "INVALID_FIELD"
    for name in FIELDS[event["type"]]:
        if event.get(name) is None:
            return "MISSING_FIELD"
        if name == "amount" and not _positive_int(event[name]):
            return "INVALID_FIELD"
        if name in ENUMS and (not isinstance(event[name], str) or event[name] not in ENUMS[name]):
            return "INVALID_FIELD"
    if event["type"] == "SESSION_START" and not isinstance(event["config"], dict):
        return "INVALID_FIELD"
    return None
