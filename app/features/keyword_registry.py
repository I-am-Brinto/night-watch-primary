"""Canonical Keyword Registry — 100% synced with official Night_Watch_Rule_Language.pdf §1.5 & §2.

SINGLE source of truth for:
- 36 event.* fields (echo_in_facts=False)
- 8 built-in facts (echo_in_facts=True)
- 49 f.* temporal features (echo_in_facts=True)

Consumed by both the Rule Compiler (Agent 2) and the Feature Engine (Agent 4).
Every feature entry explicitly encodes its official §2 definition:
- source_event_types
- grouping_key: 'account' | 'customer' | 'card' | 'device' | 'payee'
- window_minutes: Optional[int] (inclusive [t - W, t])
- filter_name: Optional[str]
- aggregation: 'count' | 'sum_amount' | 'max_amount' | 'distinct' | 'latest_field' | 'mins_since_latest'
- target_field: Optional[str] (for distinct / latest_field)
- include_current: bool (NEVER inferred from name/suffix; exact §2 table value)
- empty_behavior: 'zero' | 'missing'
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
    target_field: Optional[str] = None
    include_current: bool = False
    empty_behavior: EmptyBehavior = "missing"
    verified_source: str = "Rule Language §2"


# ---------------------------------------------------------------------------
# 1. Event fields (36 official keywords — NEVER echoed in response.facts)
# ---------------------------------------------------------------------------
EVENT_FIELD_SPECS: tuple[KeywordSpec, ...] = (
    KeywordSpec("event.type", "event", "str", False),
    KeywordSpec("event.amount", "event", "int", False),
    KeywordSpec("event.account_id", "event", "str", False),
    KeywordSpec("event.customer.id", "event", "str", False),
    KeywordSpec("event.customer.segment", "event", "str", False),
    KeywordSpec("event.customer.age_band", "event", "str", False),
    KeywordSpec("event.customer.account_age_days", "event", "int", False),
    KeywordSpec("event.customer.last_active_days", "event", "int", False),
    KeywordSpec("event.customer.avg_monthly_out", "event", "int", False),
    KeywordSpec("event.customer.home_geo", "event", "str", False),
    KeywordSpec("event.geo", "event", "str", False),
    KeywordSpec("event.device_id", "event", "str", False),
    KeywordSpec("event.rail", "event", "str", False),
    KeywordSpec("event.memo", "event", "str", False),
    KeywordSpec("event.counterparty.account_id", "event", "str", False),
    KeywordSpec("event.counterparty.bank", "event", "str", False),
    KeywordSpec("event.counterparty.name", "event", "str", False),
    KeywordSpec("event.counterparty.first_seen", "event", "str", False),
    KeywordSpec("event.agent_id", "event", "str", False),
    KeywordSpec("event.card_id", "event", "str", False),
    KeywordSpec("event.merchant.id", "event", "str", False),
    KeywordSpec("event.merchant.category", "event", "str", False),
    KeywordSpec("event.merchant.country", "event", "str", False),
    KeywordSpec("event.entry_mode", "event", "str", False),
    KeywordSpec("event.biller_category", "event", "str", False),
    KeywordSpec("event.source", "event", "str", False),
    KeywordSpec("event.source_country", "event", "str", False),
    KeywordSpec("event.success", "event", "bool", False),
    KeywordSpec("event.old_device_id", "event", "str", False),
    KeywordSpec("event.new_device_id", "event", "str", False),
    KeywordSpec("event.method", "event", "str", False),
    KeywordSpec("event.beneficiary.account_id", "event", "str", False),
    KeywordSpec("event.beneficiary.bank", "event", "str", False),
    KeywordSpec("event.beneficiary.name", "event", "str", False),
    KeywordSpec("event.ref_seq", "event", "int", False),
    KeywordSpec("event.verdict", "event", "str", False),
)

# ---------------------------------------------------------------------------
# 2. Built-in facts (8 official keywords — echoed in response.facts)
# ---------------------------------------------------------------------------
BUILTIN_FACT_SPECS: tuple[KeywordSpec, ...] = (
    KeywordSpec("account.balance", "builtin", "int", True, verified_source="Rule Language §1.5 & §2 p.11"),
    KeywordSpec("txn.hour", "builtin", "int", True, verified_source="Rule Language §1.5 & §2 p.11"),
    KeywordSpec("txn.geo_is_home", "builtin", "bool", True, verified_source="Rule Language §1.5 & §2 p.11"),
    KeywordSpec("txn.amount_pct_of_monthly_avg", "builtin", "int", True, verified_source="Rule Language §1.5 & §2 p.11"),
    KeywordSpec("counterparty.is_new", "builtin", "bool", True, verified_source="Rule Language §1.5 & §2 p.11"),
    KeywordSpec("counterparty.first_seen_days", "builtin", "int", True, verified_source="Rule Language §1.5 & §2 p.11"),
    KeywordSpec("counterparty.confirmed_fraud", "builtin", "bool", True, verified_source="Rule Language §1.5 & §2 p.11"),
    KeywordSpec("counterparty.mins_since_beneficiary_add", "builtin", "int", True, verified_source="Rule Language §1.5 & §2 p.11"),
)

# ---------------------------------------------------------------------------
# 3. Temporal features (49 official f.* keywords — echoed in response.facts)
# ---------------------------------------------------------------------------
MONEY_OUT_NAMES = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")

FEATURE_SPECS: tuple[KeywordSpec, ...] = (
    # Page 11
    KeywordSpec(
        "f.agents_90m", "feature", "int", True,
        source_event_types=("MFS_CASHOUT",), grouping_key="account", window_minutes=90,
        aggregation="distinct", target_field="event.agent_id",
        include_current=True, empty_behavior="zero", verified_source="Rule Language §2 p.11",
    ),
    KeywordSpec(
        "f.bills_20m", "feature", "int", True,
        source_event_types=("BILL_PAY",), grouping_key="account", window_minutes=20,
        aggregation="count", include_current=False, empty_behavior="zero",
        verified_source="Rule Language §2 p.11",
    ),
    KeywordSpec(
        "f.card_30m", "feature", "int", True,
        source_event_types=("CARD_TXN",), grouping_key="card", window_minutes=30,
        aggregation="count", include_current=False, empty_behavior="zero",
        verified_source="Rule Language §2 p.11",
    ),
    # Page 12
    KeywordSpec(
        "f.card_cnt_5m", "feature", "int", True,
        source_event_types=("CARD_TXN",), grouping_key="card", window_minutes=5,
        aggregation="count", include_current=False, empty_behavior="zero",
        verified_source="Rule Language §2 p.12",
    ),
    KeywordSpec(
        "f.card_count_10m", "feature", "int", True,
        source_event_types=("CARD_TXN",), grouping_key="card", window_minutes=10,
        aggregation="count", include_current=False, empty_behavior="zero",
        verified_source="Rule Language §2 p.12",
    ),
    KeywordSpec(
        "f.card_max_120m", "feature", "int", True,
        source_event_types=("CARD_TXN",), grouping_key="card", window_minutes=120,
        aggregation="max_amount", include_current=True, empty_behavior="missing",
        verified_source="Rule Language §2 p.12",
    ),
    KeywordSpec(
        "f.card_max_30m", "feature", "int", True,
        source_event_types=("CARD_TXN",), grouping_key="card", window_minutes=30,
        aggregation="max_amount", include_current=False, empty_behavior="missing",
        verified_source="Rule Language §2 p.12",
    ),
    KeywordSpec(
        "f.card_txn_15m", "feature", "int", True,
        source_event_types=("CARD_TXN",), grouping_key="card", window_minutes=15,
        aggregation="count", include_current=False, empty_behavior="zero",
        verified_source="Rule Language §2 p.12",
    ),
    KeywordSpec(
        "f.cash_count_60m", "feature", "int", True,
        source_event_types=("MFS_CASHOUT",), grouping_key="customer", window_minutes=60,
        aggregation="count", include_current=False, empty_behavior="zero",
        verified_source="Rule Language §2 p.12",
    ),
    KeywordSpec(
        "f.cash_max_45m", "feature", "int", True,
        source_event_types=("MFS_CASHOUT",), grouping_key="account", window_minutes=45,
        aggregation="max_amount", include_current=False, empty_behavior="missing",
        verified_source="Rule Language §2 p.12",
    ),
    KeywordSpec(
        "f.cashouts_10m", "feature", "int", True,
        source_event_types=("MFS_CASHOUT",), grouping_key="account", window_minutes=10,
        aggregation="count", include_current=False, empty_behavior="zero",
        verified_source="Rule Language §2 p.12",
    ),
    KeywordSpec(
        "f.cp_senders_30m", "feature", "int", True,
        source_event_types=("TRANSFER",), grouping_key="payee", window_minutes=30,
        aggregation="distinct", target_field="event.account_id",
        include_current=True, empty_behavior="zero", verified_source="Rule Language §2 p.12",
    ),
    KeywordSpec(
        "f.cust_amt_60m", "feature", "int", True,
        source_event_types=("TRANSFER", "LOGIN"), grouping_key="customer", window_minutes=60,
        aggregation="sum_amount", include_current=False, empty_behavior="zero",
        verified_source="Rule Language §2 p.12",
    ),
    KeywordSpec(
        "f.dev_big_60m", "feature", "int", True,
        source_event_types=("TRANSFER", "MFS_CASHOUT"), grouping_key="device", window_minutes=60,
        filter_name="amount_gte_10000", aggregation="count",
        include_current=False, empty_behavior="zero", verified_source="Rule Language §2 p.12",
    ),
    KeywordSpec(
        "f.dev_fail_30m", "feature", "int", True,
        source_event_types=("LOGIN",), grouping_key="device", window_minutes=30,
        filter_name="login_failed", aggregation="count",
        include_current=False, empty_behavior="zero", verified_source="Rule Language §2 p.12",
    ),
    # Page 13
    KeywordSpec(
        "f.dev_people_60m", "feature", "int", True,
        source_event_types=("LOGIN", "TRANSFER"), grouping_key="device", window_minutes=60,
        aggregation="distinct", target_field="event.customer.id",
        include_current=False, empty_behavior="zero", verified_source="Rule Language §2 p.13",
    ),
    KeywordSpec(
        "f.devices_60m", "feature", "int", True,
        source_event_types=("LOGIN",), grouping_key="customer", window_minutes=60,
        aggregation="distinct", target_field="event.device_id",
        include_current=False, empty_behavior="zero", verified_source="Rule Language §2 p.13",
    ),
    KeywordSpec(
        "f.failed_25m", "feature", "int", True,
        source_event_types=("LOGIN",), grouping_key="customer", window_minutes=25,
        filter_name="login_failed", aggregation="count",
        include_current=False, empty_behavior="zero", verified_source="Rule Language §2 p.13",
    ),
    *[
        KeywordSpec(
            f"f.failed_logins_{n}m", "feature", "int", True,
            source_event_types=("LOGIN",), grouping_key="customer", window_minutes=n,
            filter_name="login_failed", aggregation="count",
            include_current=False, empty_behavior="zero", verified_source="Rule Language §2 p.13",
        )
        for n in (20, 30, 45, 60)
    ],
    KeywordSpec(
        "f.last_memo", "feature", "str", True,
        source_event_types=("TRANSFER",), grouping_key="account", window_minutes=None,
        aggregation="latest_field", target_field="event.memo",
        include_current=False, empty_behavior="missing", verified_source="Rule Language §2 p.13",
    ),
    KeywordSpec(
        "f.last_out_memo", "feature", "str", True,
        source_event_types=("TRANSFER", "MFS_CASHOUT"), grouping_key="account", window_minutes=None,
        aggregation="latest_field", target_field="event.memo",
        include_current=False, empty_behavior="missing", verified_source="Rule Language §2 p.13",
    ),
    KeywordSpec(
        "f.last_reset_method", "feature", "str", True,
        source_event_types=("PASSWORD_RESET",), grouping_key="customer", window_minutes=None,
        aggregation="latest_field", target_field="event.method",
        include_current=False, empty_behavior="missing", verified_source="Rule Language §2 p.13",
    ),
    KeywordSpec(
        "f.mins_since_device_change", "feature", "int", True,
        source_event_types=("DEVICE_CHANGE",), grouping_key="customer", window_minutes=None,
        aggregation="mins_since_latest", include_current=False, empty_behavior="missing",
        verified_source="Rule Language §2 p.13",
    ),
    KeywordSpec(
        "f.mins_since_fail", "feature", "int", True,
        source_event_types=("LOGIN",), grouping_key="customer", window_minutes=None,
        filter_name="login_failed", aggregation="mins_since_latest",
        include_current=False, empty_behavior="missing", verified_source="Rule Language §2 p.13",
    ),
    KeywordSpec(
        "f.mins_since_login", "feature", "int", True,
        source_event_types=("LOGIN",), grouping_key="customer", window_minutes=None,
        filter_name="login_success", aggregation="mins_since_latest",
        include_current=False, empty_behavior="missing", verified_source="Rule Language §2 p.13",
    ),
    KeywordSpec(
        "f.mins_since_out", "feature", "int", True,
        source_event_types=MONEY_OUT_NAMES, grouping_key="account", window_minutes=None,
        aggregation="mins_since_latest", include_current=False, empty_behavior="missing",
        verified_source="Rule Language §2 p.13",
    ),
    KeywordSpec(
        "f.mins_since_reset", "feature", "int", True,
        source_event_types=("PASSWORD_RESET",), grouping_key="customer", window_minutes=None,
        aggregation="mins_since_latest", include_current=False, empty_behavior="missing",
        verified_source="Rule Language §2 p.13",
    ),
    KeywordSpec(
        "f.mins_since_sim_swap", "feature", "int", True,
        source_event_types=("SIM_SWAP",), grouping_key="customer", window_minutes=None,
        aggregation="mins_since_latest", include_current=False, empty_behavior="missing",
        verified_source="Rule Language §2 p.13",
    ),
    # Page 14
    KeywordSpec(
        "f.new_device", "feature", "str", True,
        source_event_types=("DEVICE_CHANGE",), grouping_key="customer", window_minutes=None,
        aggregation="latest_field", target_field="event.new_device_id",
        include_current=False, empty_behavior="missing", verified_source="Rule Language §2 p.14",
    ),
    KeywordSpec(
        "f.out_cnt_60m", "feature", "int", True,
        source_event_types=MONEY_OUT_NAMES, grouping_key="account", window_minutes=60,
        aggregation="count", include_current=False, empty_behavior="zero",
        verified_source="Rule Language §2 p.14",
    ),
    *[
        KeywordSpec(
            f"f.out_count_{n}m", "feature", "int", True,
            source_event_types=MONEY_OUT_NAMES, grouping_key="account", window_minutes=n,
            aggregation="count", include_current=False, empty_behavior="zero",
            verified_source="Rule Language §2 p.14",
        )
        for n in (10, 15, 20, 25, 30)
    ],
    KeywordSpec(
        "f.out_new_sum_90m", "feature", "int", True,
        source_event_types=("TRANSFER",), grouping_key="account", window_minutes=90,
        filter_name="counterparty_first_seen_null", aggregation="sum_amount",
        include_current=False, empty_behavior="zero", verified_source="Rule Language §2 p.14",
    ),
    KeywordSpec(
        "f.out_sum_30m_inc", "feature", "int", True,
        source_event_types=MONEY_OUT_NAMES, grouping_key="account", window_minutes=30,
        aggregation="sum_amount", include_current=True, empty_behavior="zero",
        verified_source="Rule Language §2 p.14",
    ),
    *[
        KeywordSpec(
            f"f.out_sum_{n}m", "feature", "int", True,
            source_event_types=MONEY_OUT_NAMES, grouping_key="account", window_minutes=n,
            aggregation="sum_amount", include_current=False, empty_behavior="zero",
            verified_source="Rule Language §2 p.14",
        )
        for n in (15, 30, 60, 90)
    ],
    KeywordSpec(
        "f.payers_60m", "feature", "int", True,
        source_event_types=("TRANSFER",), grouping_key="payee", window_minutes=60,
        aggregation="distinct", target_field="event.account_id",
        include_current=False, empty_behavior="zero", verified_source="Rule Language §2 p.14",
    ),
    KeywordSpec(
        "f.senders_15m", "feature", "int", True,
        source_event_types=("TRANSFER",), grouping_key="payee", window_minutes=15,
        aggregation="distinct", target_field="event.account_id",
        include_current=True, empty_behavior="zero", verified_source="Rule Language §2 p.14",
    ),
    KeywordSpec(
        "f.senders_to_cp_60m", "feature", "int", True,
        source_event_types=("TRANSFER",), grouping_key="payee", window_minutes=60,
        aggregation="distinct", target_field="event.account_id",
        include_current=True, empty_behavior="zero", verified_source="Rule Language §2 p.14",
    ),
    KeywordSpec(
        "f.small_card_10m", "feature", "int", True,
        source_event_types=("CARD_TXN",), grouping_key="card", window_minutes=10,
        filter_name="amount_lte_100", aggregation="count",
        include_current=False, empty_behavior="zero", verified_source="Rule Language §2 p.14",
    ),
    # Page 15
    KeywordSpec(
        "f.tr_max_60m", "feature", "int", True,
        source_event_types=("TRANSFER",), grouping_key="account", window_minutes=60,
        aggregation="max_amount", include_current=False, empty_behavior="missing",
        verified_source="Rule Language §2 p.15",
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
