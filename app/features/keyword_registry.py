"""Canonical Keyword Registry — SINGLE source of truth for event.*, built-in facts, and f.* features.

Consumed by both the Rule Compiler (Agent 2) and the Feature Engine (Agent 4).
Every feature entry explicitly specifies:
- keyword
- category: 'event' | 'builtin' | 'feature'
- value_type: 'int' | 'str' | 'bool'
- echo_in_facts: bool (False for event.*, True for builtin and f.* features)
- source_event_types: tuple of EventType names
- grouping_key: 'customer' | 'account' | 'device' | 'card' | 'payee' | 'agent' | None
- window_minutes: Optional[int]
- filter_name: Optional[str]
- aggregation: Optional[str]
- include_current: bool (NEVER inferred from name/suffix; explicitly configured per feature)
- empty_behavior: 'zero' | 'missing'
- verified_source: exact official document reference or 'extensible_default'
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional

FactCategory = Literal["event", "builtin", "feature"]
ValueType = Literal["int", "str", "bool"]
EmptyBehavior = Literal["zero", "missing"]


@dataclass(frozen=True)
class KeywordSpec:
    keyword: str
    category: FactCategory
    value_type: ValueType
    echo_in_facts: bool
    source_event_types: tuple[str, ...] = ()
    grouping_key: Optional[str] = None
    window_minutes: Optional[int] = None
    filter_name: Optional[str] = None
    aggregation: Optional[str] = None
    include_current: bool = False
    empty_behavior: EmptyBehavior = "missing"
    verified_source: str = "Problem Statement"


# ---------------------------------------------------------------------------
# 1. Event fields (event.* — NEVER echoed in response.facts per Problem Statement §8.2)
# ---------------------------------------------------------------------------
EVENT_FIELD_SPECS: tuple[KeywordSpec, ...] = (
    KeywordSpec("event.type", "event", "str", False, verified_source="PS §7.2, Night 0"),
    KeywordSpec("event.amount", "event", "int", False, verified_source="PS §7.4, Night 0"),
    KeywordSpec("event.rail", "event", "str", False, verified_source="PS §7.4"),
    KeywordSpec("event.device_id", "event", "str", False, verified_source="PS §7.4"),
    KeywordSpec("event.geo", "event", "str", False, verified_source="PS §7.4"),
    KeywordSpec("event.memo", "event", "str", False, verified_source="PS §7.4"),
    KeywordSpec("event.agent_id", "event", "str", False, verified_source="PS §7.4"),
    KeywordSpec("event.card_id", "event", "str", False, verified_source="PS §7.4"),
    KeywordSpec("event.entry_mode", "event", "str", False, verified_source="PS §7.4"),
    KeywordSpec("event.biller_category", "event", "str", False, verified_source="PS §7.4"),
    KeywordSpec("event.account_id", "event", "str", False, verified_source="PS §7.4"),
    KeywordSpec("customer.id", "event", "str", False, verified_source="PS §7.5"),
    KeywordSpec("customer.segment", "event", "str", False, verified_source="PS §7.5"),
    KeywordSpec("customer.age_band", "event", "str", False, verified_source="PS §7.5"),
    KeywordSpec("customer.account_age_days", "event", "int", False, verified_source="PS §7.5"),
    KeywordSpec("customer.last_active_days", "event", "int", False, verified_source="PS §7.5"),
    KeywordSpec("customer.avg_monthly_out", "event", "int", False, verified_source="PS §7.5"),
    KeywordSpec("customer.home_geo", "event", "str", False, verified_source="PS §7.5"),
    KeywordSpec("counterparty.account_id", "event", "str", False, verified_source="PS §7.6"),
    KeywordSpec("counterparty.bank", "event", "str", False, verified_source="PS §7.6"),
    KeywordSpec("counterparty.name", "event", "str", False, verified_source="PS §7.6"),
    KeywordSpec("counterparty.first_seen", "event", "str", False, verified_source="PS §7.6"),
    KeywordSpec("merchant.id", "event", "str", False, verified_source="PS §7.6"),
    KeywordSpec("merchant.category", "event", "str", False, verified_source="PS §7.6"),
    KeywordSpec("merchant.country", "event", "str", False, verified_source="PS §7.6"),
)

# ---------------------------------------------------------------------------
# 2. Built-in derived facts (echoed in response.facts when read by enabled rules)
# ---------------------------------------------------------------------------
BUILTIN_FACT_SPECS: tuple[KeywordSpec, ...] = (
    KeywordSpec(
        "counterparty.is_new",
        "builtin",
        "bool",
        True,
        verified_source="Night 0 seq 6 & PS §7.6",
    ),
    KeywordSpec(
        "counterparty.confirmed_fraud",
        "builtin",
        "bool",
        True,
        verified_source="PS §10.4",
    ),
    KeywordSpec(
        "device.is_new",
        "builtin",
        "bool",
        True,
        verified_source="extensible_default (PS §7.3/7.4)",
    ),
    KeywordSpec(
        "geo.is_home",
        "builtin",
        "bool",
        True,
        verified_source="extensible_default (PS §7.4/7.5)",
    ),
    KeywordSpec(
        "geo.mismatch",
        "builtin",
        "bool",
        True,
        verified_source="extensible_default (PS §7.4/7.5)",
    ),
    KeywordSpec(
        "tx.hour_dhaka",
        "builtin",
        "int",
        True,
        verified_source="extensible_default (PS §7.2)",
    ),
    KeywordSpec(
        "tx.is_night",
        "builtin",
        "bool",
        True,
        verified_source="extensible_default (PS §7.2/7.7)",
    ),
    KeywordSpec(
        "account.balance",
        "builtin",
        "int",
        True,
        verified_source="extensible_default (PS §10.1)",
    ),
    KeywordSpec(
        "tx.pct_of_balance",
        "builtin",
        "int",
        True,
        verified_source="extensible_default (PS §10.1)",
    ),
    KeywordSpec(
        "tx.multiple_of_avg_monthly_out",
        "builtin",
        "int",
        True,
        verified_source="extensible_default (PS §7.5)",
    ),
    KeywordSpec(
        "merchant.is_foreign",
        "builtin",
        "bool",
        True,
        verified_source="extensible_default (PS §7.6)",
    ),
)

# ---------------------------------------------------------------------------
# 3. Temporal / historical features (f.* — echoed in response.facts when read)
# ---------------------------------------------------------------------------
MONEY_OUT_NAMES = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
MONEY_IN_NAMES = ("SALARY_CREDIT", "REMITTANCE_IN")

FEATURE_SPECS: tuple[KeywordSpec, ...] = (
    # --- Verified directly from Night 0 ---
    KeywordSpec(
        keyword="f.mins_since_sim_swap",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("SIM_SWAP",),
        grouping_key="customer",
        window_minutes=None,
        aggregation="mins_since_latest",
        include_current=False,
        empty_behavior="missing",
        verified_source="Night 0 seq 6 (23:20 - 23:05 = 15)",
    ),
    KeywordSpec(
        keyword="f.out_count_10m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=MONEY_OUT_NAMES,
        grouping_key="account",
        window_minutes=10,
        aggregation="count",
        include_current=False,
        empty_behavior="zero",
        verified_source="Night 0 seq 1/5/6 ('in the 10 minutes before this one' = 0)",
    ),
    KeywordSpec(
        keyword="f.failed_logins_45m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("LOGIN",),
        grouping_key="customer",
        window_minutes=45,
        filter_name="login_failed",
        aggregation="count",
        include_current=False,
        empty_behavior="zero",
        verified_source="Night 0 seq 5/6 (22:40 & 23:03 both within 45m of 23:20 -> 2)",
    ),
    # --- Standard temporal features aligned with PS §7.3 & §8.3 fraud families ---
    KeywordSpec(
        keyword="f.mins_since_password_reset",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("PASSWORD_RESET",),
        grouping_key="customer",
        window_minutes=None,
        aggregation="mins_since_latest",
        include_current=False,
        empty_behavior="missing",
        verified_source="extensible_default (PS §7.3)",
    ),
    KeywordSpec(
        keyword="f.mins_since_device_change",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("DEVICE_CHANGE",),
        grouping_key="customer",
        window_minutes=None,
        aggregation="mins_since_latest",
        include_current=False,
        empty_behavior="missing",
        verified_source="extensible_default (PS §7.3)",
    ),
    KeywordSpec(
        keyword="f.mins_since_beneficiary_add",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("BENEFICIARY_ADD",),
        grouping_key="customer",
        window_minutes=None,
        aggregation="mins_since_latest",
        include_current=False,
        empty_behavior="missing",
        verified_source="extensible_default (PS §7.3)",
    ),
    KeywordSpec(
        keyword="f.mins_since_last_in",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=MONEY_IN_NAMES + ("TRANSFER",),
        grouping_key="account",
        window_minutes=None,
        filter_name="incoming_credit_to_account",
        aggregation="mins_since_latest",
        include_current=False,
        empty_behavior="missing",
        verified_source="extensible_default (MULE_ACTIVITY)",
    ),
    KeywordSpec(
        keyword="f.failed_logins_15m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("LOGIN",),
        grouping_key="customer",
        window_minutes=15,
        filter_name="login_failed",
        aggregation="count",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (ACCOUNT_TAKEOVER)",
    ),
    KeywordSpec(
        keyword="f.failed_logins_60m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("LOGIN",),
        grouping_key="customer",
        window_minutes=60,
        filter_name="login_failed",
        aggregation="count",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (ACCOUNT_TAKEOVER)",
    ),
    KeywordSpec(
        keyword="f.out_count_30m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=MONEY_OUT_NAMES,
        grouping_key="account",
        window_minutes=30,
        aggregation="count",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default",
    ),
    KeywordSpec(
        keyword="f.out_count_60m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=MONEY_OUT_NAMES,
        grouping_key="account",
        window_minutes=60,
        aggregation="count",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default",
    ),
    KeywordSpec(
        keyword="f.out_sum_10m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=MONEY_OUT_NAMES,
        grouping_key="account",
        window_minutes=10,
        aggregation="sum_amount",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default",
    ),
    KeywordSpec(
        keyword="f.out_sum_60m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=MONEY_OUT_NAMES,
        grouping_key="account",
        window_minutes=60,
        aggregation="sum_amount",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default",
    ),
    KeywordSpec(
        keyword="f.in_sum_30m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=MONEY_IN_NAMES + ("TRANSFER",),
        grouping_key="account",
        window_minutes=30,
        filter_name="incoming_credit_to_account",
        aggregation="sum_amount",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (MULE_ACTIVITY)",
    ),
    KeywordSpec(
        keyword="f.in_sum_60m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=MONEY_IN_NAMES + ("TRANSFER",),
        grouping_key="account",
        window_minutes=60,
        filter_name="incoming_credit_to_account",
        aggregation="sum_amount",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (MULE_ACTIVITY)",
    ),
    KeywordSpec(
        keyword="f.in_count_30m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=MONEY_IN_NAMES + ("TRANSFER",),
        grouping_key="account",
        window_minutes=30,
        filter_name="incoming_credit_to_account",
        aggregation="count",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (MULE_ACTIVITY)",
    ),
    KeywordSpec(
        keyword="f.card_count_10m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("CARD_TXN",),
        grouping_key="card",
        window_minutes=10,
        aggregation="count",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (CARD_TESTING)",
    ),
    KeywordSpec(
        keyword="f.card_small_count_10m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("CARD_TXN",),
        grouping_key="card",
        window_minutes=10,
        filter_name="small_card_txn",
        aggregation="count",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (CARD_TESTING)",
    ),
    KeywordSpec(
        keyword="f.card_distinct_merchants_10m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("CARD_TXN",),
        grouping_key="card",
        window_minutes=10,
        aggregation="distinct_merchants",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (CARD_TESTING)",
    ),
    KeywordSpec(
        keyword="f.distinct_payees_60m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("TRANSFER",),
        grouping_key="account",
        window_minutes=60,
        aggregation="distinct_payees",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (MULE_ACTIVITY)",
    ),
    KeywordSpec(
        keyword="f.distinct_senders_to_payee_60m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("TRANSFER",),
        grouping_key="payee",
        window_minutes=60,
        aggregation="distinct_customers",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (MULE_ACTIVITY)",
    ),
    KeywordSpec(
        keyword="f.distinct_accounts_on_device_60m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("LOGIN", "TRANSFER", "DEVICE_CHANGE", "PASSWORD_RESET"),
        grouping_key="device",
        window_minutes=60,
        aggregation="distinct_customers",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (ACCOUNT_TAKEOVER / MULE_ACTIVITY)",
    ),
    KeywordSpec(
        keyword="f.mfs_count_30m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("MFS_CASHOUT",),
        grouping_key="account",
        window_minutes=30,
        aggregation="count",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (MFS_CASHOUT)",
    ),
    KeywordSpec(
        keyword="f.mfs_sum_60m",
        category="feature",
        value_type="int",
        echo_in_facts=True,
        source_event_types=("MFS_CASHOUT",),
        grouping_key="account",
        window_minutes=60,
        aggregation="sum_amount",
        include_current=False,
        empty_behavior="zero",
        verified_source="extensible_default (MFS_CASHOUT)",
    ),
)

ALL_KEYWORD_SPECS: tuple[KeywordSpec, ...] = (
    EVENT_FIELD_SPECS + BUILTIN_FACT_SPECS + FEATURE_SPECS
)

KEYWORD_REGISTRY: dict[str, KeywordSpec] = {
    spec.keyword: spec for spec in ALL_KEYWORD_SPECS
}


def get_keyword_spec(keyword: str) -> Optional[KeywordSpec]:
    """Look up a published keyword in the canonical registry."""
    return KEYWORD_REGISTRY.get(keyword)


def is_echoed_fact(keyword: str) -> bool:
    """True iff this keyword should be echoed in response.facts when read by an enabled rule."""
    spec = KEYWORD_REGISTRY.get(keyword)
    if spec is None:
        return False
    return spec.echo_in_facts
