"""Canonical shared data models, enums, and exceptions for Night Watch.

Dependency rule: This module MUST NOT import FastAPI, rules, features, banking, or core.
All other modules depend on these canonical types.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Literal, Optional


class EventType(str, Enum):
    ANALYST_VERDICT = "ANALYST_VERDICT"
    BENEFICIARY_ADD = "BENEFICIARY_ADD"
    BILL_PAY = "BILL_PAY"
    CARD_TXN = "CARD_TXN"
    DEVICE_CHANGE = "DEVICE_CHANGE"
    LOGIN = "LOGIN"
    MFS_CASHOUT = "MFS_CASHOUT"
    PASSWORD_RESET = "PASSWORD_RESET"
    REMITTANCE_IN = "REMITTANCE_IN"
    RULES_UPDATE = "RULES_UPDATE"
    SALARY_CREDIT = "SALARY_CREDIT"
    SESSION_END = "SESSION_END"
    SESSION_START = "SESSION_START"
    SIM_SWAP = "SIM_SWAP"
    TRANSFER = "TRANSFER"


MONEY_IN_TYPES: frozenset[EventType] = frozenset({
    EventType.SALARY_CREDIT,
    EventType.REMITTANCE_IN,
})

MONEY_OUT_TYPES: frozenset[EventType] = frozenset({
    EventType.TRANSFER,
    EventType.MFS_CASHOUT,
    EventType.CARD_TXN,
    EventType.BILL_PAY,
})

MONEY_EVENT_TYPES: frozenset[EventType] = MONEY_IN_TYPES | MONEY_OUT_TYPES

VALID_RAILS: frozenset[str] = frozenset({"NPSB", "BEFTN", "RTGS", "INTERNAL"})
VALID_ENTRY_MODES: frozenset[str] = frozenset({"ONLINE", "POS"})
VALID_VERDICTS: frozenset[str] = frozenset({"FRAUD", "LEGIT"})
VALID_SEGMENTS: frozenset[str] = frozenset({
    "STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"
})
VALID_AGE_BANDS: frozenset[str] = frozenset({"18-25", "26-35", "36-45", "46-59", "60+"})
VALID_DECISIONS: frozenset[str] = frozenset({"APPROVE", "HOLD", "DECLINE", "ACK"})
VALID_RULE_DECISIONS: frozenset[str] = frozenset({"APPROVE", "HOLD", "DECLINE"})
VALID_RULE_REASONS: frozenset[str] = frozenset({
    "ACCOUNT_TAKEOVER",
    "MULE_ACTIVITY",
    "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING",
    "DORMANT_REACTIVATION",
    "NONE",
})
SYSTEM_REASON_CODES: frozenset[str] = frozenset({
    "ACCOUNT_FROZEN",
    "INSUFFICIENT_FUNDS",
    "HOLD_CAPACITY_EXCEEDED",
})


class NightWatchError(Exception):
    """Base structured HTTP error carrying exact status code and official error code."""

    def __init__(self, status_code: int, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.status_code = status_code
        self.code = code
        self.detail = detail

    def to_body(self) -> dict[str, str]:
        return {"error": self.code}


class ValidationError(NightWatchError):
    """400 validation error — MUST NOT consume seq or mutate session state."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(400, code, detail)


class ConflictError(NightWatchError):
    """409 conflict error (PAYLOAD_MISMATCH or STALE_SEQ)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(409, code, detail)


class CompilationError(NightWatchError):
    """422 COMPILATION_FAILED — DOES consume seq turn (Rule Language §1.8)."""

    def __init__(self, detail: str = "Rule compilation failed") -> None:
        super().__init__(422, "COMPILATION_FAILED", detail)


@dataclass(frozen=True)
class CanonicalEvent:
    """Validated canonical event passed through the protocol, feature, rule, and ledger layers."""

    session_id: str
    seq: int
    type: EventType
    ts: datetime
    ts_raw: str
    received_at: datetime
    received_at_raw: str
    raw_payload: dict[str, Any]
    canonical_payload_json: str

    @property
    def customer(self) -> Optional[dict[str, Any]]:
        val = self.raw_payload.get("customer")
        return val if isinstance(val, dict) else None

    @property
    def customer_id(self) -> Optional[str]:
        cust = self.customer
        return cust["id"] if cust and isinstance(cust.get("id"), str) else None

    @property
    def account_id(self) -> Optional[str]:
        val = self.raw_payload.get("account_id")
        return val if isinstance(val, str) else None

    @property
    def amount(self) -> Optional[int]:
        val = self.raw_payload.get("amount")
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        return None

    @property
    def is_money_in(self) -> bool:
        return self.type in MONEY_IN_TYPES

    @property
    def is_money_out(self) -> bool:
        return self.type in MONEY_OUT_TYPES

    @property
    def is_money_event(self) -> bool:
        return self.type in MONEY_EVENT_TYPES


@dataclass
class AccountState:
    """Mutable banking account state within a session (integer Taka arithmetic)."""

    account_id: str
    customer_id: str
    opening_balance: int
    available_balance: int
    reserved_balance: int = 0
    frozen: bool = False


@dataclass
class HoldRecord:
    """Represents a reserved HOLD awaiting optional ANALYST_VERDICT."""

    ref_seq: int
    account_id: str
    customer_id: str
    amount: int
    event_type: EventType
    dhaka_hour_key: str  # e.g. "2026-12-10T23"
    rail: Optional[str] = None
    counterparty_account_id: Optional[str] = None
    status: Literal["OPEN", "RELEASED", "CAPTURED"] = "OPEN"
    verdict_seq: Optional[int] = None


@dataclass(frozen=True)
class ResponseCacheEntry:
    """Stored exact HTTP response for idempotency."""

    seq: int
    canonical_payload_json: str
    status_code: int
    body: dict[str, Any]


@dataclass(frozen=True)
class SessionConfig:
    """Parsed SESSION_START config."""

    night_start: datetime
    night_end: datetime
    hold_capacity_per_hour: int
    gap_timeout_ms: int


@dataclass(frozen=True)
class RuleEvaluationResult:
    """Deterministic output of evaluating a compiled ruleset against computed facts."""

    decision: str  # APPROVE | HOLD | DECLINE
    reason_codes: list[str]
    matched_rules: list[str]
    should_freeze: bool
    used_default: bool


@dataclass(frozen=True)
class FactsResult:
    """Computed facts for a money event reaching the rule engine."""

    all_values: dict[str, Any]  # Includes event.* + built-in facts + f.* features
    echo_facts: dict[str, Any]  # Only built-in facts and f.* features referenced by enabled rules


@dataclass
class HistoryEntry:
    """A valid, processed event stored in session history in seq order."""

    event: CanonicalEvent
    decision: str
    reason_codes: list[str] = field(default_factory=list)


@dataclass
class PendingEventEntry:
    """An out-of-order event waiting in the session's sequence buffer."""

    event: CanonicalEvent
    future: asyncio.Future[tuple[int, dict[str, Any]]]


@dataclass
class SessionState:
    """Complete isolated state for a single simulated night (session_id)."""

    session_id: str
    config: SessionConfig
    active_ruleset: Optional[Any] = None  # CompiledRuleset (typed in app.rules.ast_schema)
    default_decision: str = "APPROVE"
    default_reason: str = "NONE"

    # Sequence coordination
    next_expected_seq: int = 1
    pending_events: dict[int, PendingEventEntry] = field(default_factory=dict)
    skipped_seqs: set[int] = field(default_factory=set)
    gap_timer_handle: Optional[asyncio.TimerHandle] = None
    gap_timer_target_seq: Optional[int] = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    # Idempotency & history
    response_cache: dict[int, ResponseCacheEntry] = field(default_factory=dict)
    history: list[HistoryEntry] = field(default_factory=list)
    processed_events_by_seq: dict[int, CanonicalEvent] = field(default_factory=dict)

    # Banking state
    accounts: dict[str, AccountState] = field(default_factory=dict)
    customer_to_account: dict[str, str] = field(default_factory=dict)
    holds: dict[int, HoldRecord] = field(default_factory=dict)
    hourly_hold_counts: dict[str, int] = field(default_factory=dict)
    confirmed_fraud_payees: set[str] = field(default_factory=set)

    # Feature acceleration indexes (updated only when valid event is committed to history)
    events_by_customer: dict[str, list[HistoryEntry]] = field(default_factory=dict)
    events_by_account: dict[str, list[HistoryEntry]] = field(default_factory=dict)
    events_by_device: dict[str, list[HistoryEntry]] = field(default_factory=dict)
    events_by_card: dict[str, list[HistoryEntry]] = field(default_factory=dict)
    events_by_payee: dict[str, list[HistoryEntry]] = field(default_factory=dict)
    events_by_agent: dict[str, list[HistoryEntry]] = field(default_factory=dict)
    known_devices_by_customer: dict[str, set[str]] = field(default_factory=dict)
    known_payees_by_customer: dict[str, set[str]] = field(default_factory=dict)
    beneficiaries_by_customer: dict[str, set[str]] = field(default_factory=dict)

    ended: bool = False
