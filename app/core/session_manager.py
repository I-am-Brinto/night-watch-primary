"""Session lifecycle, isolation, and session/account validation for Night Watch.

Dependency rule: Imports only stdlib and ``app.state.models``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from app.state.models import (
    AccountState,
    CanonicalEvent,
    EventType,
    SessionConfig,
    SessionState,
    VALID_RULE_DECISIONS,
    ValidationError,
)


def _parse_iso_datetime(value: Any, field_name: str) -> datetime:
    """Parse an ISO-8601 datetime string (or pass through a datetime instance)."""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("INVALID_FIELD", f"Invalid datetime for {field_name}")
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValidationError("INVALID_FIELD", f"Invalid ISO-8601 datetime for {field_name}: {value}") from exc


def _parse_non_negative_int(value: Any, field_name: str, *, default: Optional[int] = None) -> int:
    """Validate and return a non-negative integer (rejecting booleans)."""
    if value is None and default is not None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationError("INVALID_FIELD", f"{field_name} must be a non-negative integer")
    return value


def validate_event_accounts(session: SessionState, event: CanonicalEvent) -> None:
    """Validate that money events reference known accounts in ``session``.

    Raises ``ValidationError("UNKNOWN_ACCOUNT")`` (HTTP 400) before any sequence
    consumption or state mutation.
    """
    if not event.is_money_event:
        return

    account_id = event.account_id
    if not account_id or account_id not in session.accounts:
        raise ValidationError("UNKNOWN_ACCOUNT", f"Unknown account_id: {account_id!r}")

    if event.type == EventType.TRANSFER:
        rail = event.raw_payload.get("rail")
        if rail == "INTERNAL":
            counterparty = event.raw_payload.get("counterparty")
            cp_account_id = (
                counterparty.get("account_id") if isinstance(counterparty, dict) else None
            )
            if not isinstance(cp_account_id, str) or cp_account_id not in session.accounts:
                raise ValidationError(
                    "UNKNOWN_ACCOUNT",
                    f"Unknown internal transfer counterparty account_id: {cp_account_id!r}",
                )


class SessionManager:
    """Registry of isolated ``SessionState`` objects keyed by ``session_id``."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}

    def get_session(self, session_id: str) -> Optional[SessionState]:
        """Return the ``SessionState`` for ``session_id``, or ``None`` if not started."""
        return self._sessions.get(session_id)

    def has_session(self, session_id: str) -> bool:
        """Return ``True`` if ``session_id`` has been initialized."""
        return session_id in self._sessions

    def list_session_ids(self) -> list[str]:
        """Return all active session IDs."""
        return list(self._sessions.keys())

    def require_session(self, event: CanonicalEvent) -> SessionState:
        """Return the session for a non-SESSION_START event, or raise 400 UNKNOWN_SESSION."""
        session = self._sessions.get(event.session_id)
        if session is None:
            raise ValidationError(
                "UNKNOWN_SESSION",
                f"Session {event.session_id!r} has not received SESSION_START",
            )
        return session

    def validate_event_accounts(self, session: SessionState, event: CanonicalEvent) -> None:
        """Validate money-event account references against ``session.accounts``."""
        validate_event_accounts(session, event)

    def create_session_from_start(self, event: CanonicalEvent) -> SessionState:
        """Build and register a new isolated ``SessionState`` from a ``SESSION_START`` event.

        Parses ``config`` (night_start, night_end, hold_capacity_per_hour, gap_timeout_ms),
        initializes all ``AccountState`` entries from ``config.accounts``, builds
        ``customer_to_account``, and extracts ``default_decision`` / ``default_reason``
        from ``config.rules.default`` when present.
        """
        if event.type != EventType.SESSION_START:
            raise ValidationError("INVALID_FIELD", "create_session_from_start requires SESSION_START")
        if event.session_id in self._sessions:
            raise ValueError(f"Session {event.session_id!r} already exists")

        config_raw = event.raw_payload.get("config")
        if not isinstance(config_raw, dict):
            raise ValidationError("MISSING_FIELD", "SESSION_START requires a 'config' object")

        night_start = _parse_iso_datetime(config_raw.get("night_start"), "config.night_start")
        night_end = _parse_iso_datetime(config_raw.get("night_end"), "config.night_end")
        hold_capacity_per_hour = _parse_non_negative_int(
            config_raw.get("hold_capacity_per_hour"),
            "config.hold_capacity_per_hour",
        )
        gap_timeout_ms = _parse_non_negative_int(
            config_raw.get("gap_timeout_ms"),
            "config.gap_timeout_ms",
            default=1500,
        )

        session_config = SessionConfig(
            night_start=night_start,
            night_end=night_end,
            hold_capacity_per_hour=hold_capacity_per_hour,
            gap_timeout_ms=gap_timeout_ms,
        )

        accounts_raw = config_raw.get("accounts")
        if not isinstance(accounts_raw, list):
            raise ValidationError("INVALID_FIELD", "config.accounts must be a list")

        accounts: dict[str, AccountState] = {}
        customer_to_account: dict[str, str] = {}
        for idx, acc in enumerate(accounts_raw):
            if not isinstance(acc, dict):
                raise ValidationError("INVALID_FIELD", f"config.accounts[{idx}] must be an object")
            account_id = acc.get("account_id")
            customer_id = acc.get("customer_id")
            if not isinstance(account_id, str) or not account_id:
                raise ValidationError("INVALID_FIELD", f"config.accounts[{idx}].account_id is invalid")
            if not isinstance(customer_id, str) or not customer_id:
                raise ValidationError("INVALID_FIELD", f"config.accounts[{idx}].customer_id is invalid")

            raw_balance = acc["balance"] if "balance" in acc else acc.get("opening_balance")
            opening_balance = _parse_non_negative_int(
                raw_balance,
                f"config.accounts[{idx}].balance",
            )
            frozen = bool(acc.get("frozen", False))
            accounts[account_id] = AccountState(
                account_id=account_id,
                customer_id=customer_id,
                opening_balance=opening_balance,
                available_balance=opening_balance,
                reserved_balance=0,
                frozen=frozen,
            )
            customer_to_account[customer_id] = account_id

        default_decision = "APPROVE"
        default_reason = "NONE"
        rules_raw = config_raw.get("rules")
        if isinstance(rules_raw, dict):
            default_raw = rules_raw.get("default")
            if isinstance(default_raw, dict):
                cand_decision = default_raw.get("decision")
                if isinstance(cand_decision, str) and cand_decision in VALID_RULE_DECISIONS:
                    default_decision = cand_decision
                cand_reason = default_raw.get("reason") or default_raw.get("reason_code")
                if isinstance(cand_reason, str) and cand_reason:
                    default_reason = cand_reason

        session = SessionState(
            session_id=event.session_id,
            config=session_config,
            default_decision=default_decision,
            default_reason=default_reason,
            accounts=accounts,
            customer_to_account=customer_to_account,
        )
        self._sessions[event.session_id] = session
        return session

    def remove_session(self, session_id: str) -> None:
        """Remove a session and cancel its gap timer if active (primarily for cleanup/tests)."""
        session = self._sessions.pop(session_id, None)
        if session is not None and session.gap_timer_handle is not None:
            session.gap_timer_handle.cancel()
            session.gap_timer_handle = None
            session.gap_timer_target_seq = None

    def clear(self) -> None:
        """Cancel all timers and remove all sessions (primarily for cleanup/tests)."""
        for session_id in list(self._sessions.keys()):
            self.remove_session(session_id)
