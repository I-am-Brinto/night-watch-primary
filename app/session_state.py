from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class AccountState:
    account_id: str
    customer_id: str
    opening_balance: int
    available_balance: int


@dataclass
class NightState:
    session_id: str
    night_start: datetime
    night_end: datetime
    hold_capacity_per_hour: int
    gap_timeout_ms: int

    accounts: dict[str, AccountState] = field(default_factory=dict)
    customer_profiles: dict[str, dict] = field(default_factory=dict)

    active_ruleset: dict | None = None
    compiled_rules: Any = None

    history: list[dict] = field(default_factory=list)
    last_event_ts: datetime | None = None

    frozen_accounts: set[str] = field(default_factory=set)
    open_holds: dict[int, dict] = field(default_factory=dict)
    confirmed_fraud_payees: set[str] = field(default_factory=set)
    hold_usage: dict[str, int] = field(default_factory=dict)

    ended: bool = False

    @classmethod
    def from_session_start(cls, event):
        config = event["config"]

        start = datetime.fromisoformat(config["night_start"])
        end = datetime.fromisoformat(config["night_end"])

        state = cls(
            session_id=event["session_id"],
            night_start=start,
            night_end=end,
            hold_capacity_per_hour=config["hold_capacity_per_hour"],
            gap_timeout_ms=config["gap_timeout_ms"],
            active_ruleset=config["rules"],
            last_event_ts=datetime.fromisoformat(event["ts"]),
        )

        for item in config["accounts"]:
            account_id = item["account_id"]

            if account_id in state.accounts:
                raise ValueError("Duplicate account_id in session config")

            customer_id = item["customer_id"]

            if any(
                account.customer_id == customer_id
                for account in state.accounts.values()
            ):
                raise ValueError(
                    "A customer cannot own multiple accounts in one session"
                )

            state.accounts[account_id] = AccountState(
                account_id=account_id,
                customer_id=item["customer_id"],
                opening_balance=item["balance"],
                available_balance=item["balance"],
            )

        return state

    def validate_event_context(self, event):
        """
        Validate constraints that require existing session state.

        Return an official error code or None.
        This method does not mutate session state.
        """

        if self.ended:
            return "INVALID_FIELD"

        event_ts = datetime.fromisoformat(event["ts"])

        # Event time must increase with sequence.
        if (
            self.last_event_ts is not None
            and event_ts <= self.last_event_ts
        ):
            return "INVALID_FIELD"

        # Session time boundaries.
        if not (self.night_start <= event_ts <= self.night_end):
            return "INVALID_FIELD"

        customer = event.get("customer")

        if customer is not None:
            customer_id = customer["id"]

            # Every event customer must belong to a configured account.
            known_customers = {
                account.customer_id
                for account in self.accounts.values()
            }

            if customer_id not in known_customers:
                return "INVALID_FIELD"

            # A customer profile is immutable during one night.
            existing = self.customer_profiles.get(customer_id)

            if existing is not None and existing != customer:
                return "INVALID_FIELD"

        account_id = event.get("account_id")

        if account_id is not None:
            account = self.accounts.get(account_id)

            if account is None:
                return "UNKNOWN_ACCOUNT"

            if customer is not None:
                if account.customer_id != customer["id"]:
                    return "INVALID_FIELD"

        # INTERNAL transfers must target another configured A- account.
        if (
            event["type"] == "TRANSFER"
            and event["rail"] == "INTERNAL"
        ):
            receiver_id = event["counterparty"]["account_id"]

            receiver = self.accounts.get(receiver_id)

            if receiver is None:
                return "UNKNOWN_ACCOUNT"

            if receiver_id == event["account_id"]:
                return "INVALID_FIELD"

        return None

    def record_event(self, event):
        """
        Record an event after it has successfully passed processing.

        Call only after all non-consuming validation has passed.
        """

        event_ts = datetime.fromisoformat(event["ts"])

        customer = event.get("customer")

        if customer is not None:
            customer_id = customer["id"]
            self.customer_profiles.setdefault(
                customer_id,
                dict(customer),
            )

        self.history.append(dict(event))
        self.last_event_ts = event_ts

        if event["type"] == "RULES_UPDATE":
            self.active_ruleset = event["rules"]

        if event["type"] == "SESSION_END":
            self.ended = True
