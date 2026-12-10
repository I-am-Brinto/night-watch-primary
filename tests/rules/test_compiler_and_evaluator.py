"""Comprehensive unit tests for Night Watch rule compiler, evaluator, and policy.

Synced with official Night_Watch_Rule_Language.pdf (§1.3–§1.7, §2).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.features.keyword_registry import (
    BUILTIN_FACT_SPECS,
    FEATURE_SPECS,
    KEYWORD_REGISTRY,
)
from app.rules.ast_schema import (
    MAX_AST_DEPTH,
    AllCondition,
    AnyCondition,
    CompiledRule,
    CompiledRuleset,
    LeafCondition,
    NotCondition,
    RuleOutcome,
)
from app.rules.compiler import clear_compiler_cache, compile_ruleset
from app.rules.evaluator import eval_condition, evaluate_rules
from app.rules.policy import combine_matched_outcomes
from app.state.models import CompilationError

FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "Night_Watch_Night_0.json"


def _make_ruleset(rules: list[dict], default_decision: str = "APPROVE", default_reason: str = "NONE") -> dict:
    return {
        "version": "R-test",
        "default": {"decision": default_decision, "reason": default_reason},
        "rules": rules,
    }


def _compile_single(text: str) -> CompiledRule:
    rs = compile_ruleset(_make_ruleset([{"id": "R-1", "priority": 10, "enabled": True, "text": text}]))
    return rs.rules[0]


# ---------------------------------------------------------------------------
# 1. Night 0 Official Fixture Rules (Rule Language p. 8 exact AST)
# ---------------------------------------------------------------------------


class TestNight0Rules:
    def test_compile_night0_r1_and_r2_exact_p8_ast(self) -> None:
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        r1_raw = fixture["deliveries"][0]["event"]["config"]["rules"]
        r2_raw = fixture["deliveries"][4]["event"]["rules"]

        r1 = compile_ruleset(r1_raw)
        r2 = compile_ruleset(r2_raw)

        expected_ato2_ast = AllCondition(
            (
                LeafCondition("f.mins_since_sim_swap", "lte", 60),
                LeafCondition("counterparty.is_new", "eq", True),
                AnyCondition(
                    (
                        LeafCondition("event.amount", "gte", 50000),
                        LeafCondition("f.out_count_10m", "gte", 1),
                    )
                ),
            )
        )

        assert r1.version == "R-1"
        assert len(r1.rules) == 1
        ato2_r1 = r1.rules[0]
        assert ato2_r1.id == "R-ATO-02"
        assert ato2_r1.priority == 10
        assert ato2_r1.outcome == RuleOutcome("DECLINE", "ACCOUNT_TAKEOVER", freeze=True)
        assert ato2_r1.stop is True
        assert ato2_r1.condition == expected_ato2_ast
        assert ato2_r1.referenced_facts == (
            "f.mins_since_sim_swap",
            "counterparty.is_new",
            "event.amount",
            "f.out_count_10m",
        )

        assert r2.version == "R-2"
        assert [r.id for r in r2.rules] == ["R-ATO-02", "R-ATO-03"]
        ato2_r2, ato3_r2 = r2.rules

        # R-ATO-02 in R-1 and R-2 compile to the exact same canonical p. 8 AST!
        assert ato2_r2.condition == expected_ato2_ast
        assert ato2_r2.outcome == ato2_r1.outcome
        assert ato2_r2.stop is True

        assert ato3_r2.id == "R-ATO-03"
        assert ato3_r2.priority == 20
        assert ato3_r2.outcome == RuleOutcome("HOLD", "ACCOUNT_TAKEOVER", freeze=False)
        assert ato3_r2.stop is False
        assert ato3_r2.condition == AllCondition(
            (
                LeafCondition("f.failed_logins_45m", "gte", 2),
                LeafCondition("f.mins_since_sim_swap", "lte", 60),
            )
        )

        # Enabled referenced facts order matches Night 0 seq 6 echoed facts order
        assert r2.enabled_referenced_facts() == [
            "f.mins_since_sim_swap",
            "counterparty.is_new",
            "event.amount",
            "f.out_count_10m",
            "f.failed_logins_45m",
        ]

    def test_evaluate_night0_seq6_facts(self) -> None:
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        r2 = compile_ruleset(fixture["deliveries"][4]["event"]["rules"])

        facts_seq6 = {
            "event.type": "TRANSFER",
            "event.amount": 15000,
            "f.mins_since_sim_swap": 15,
            "counterparty.is_new": True,
            "f.out_count_10m": 0,
            "f.failed_logins_45m": 2,
        }
        res = evaluate_rules(r2, facts_seq6)
        assert res.decision == "HOLD"
        assert res.reason_codes == ["ACCOUNT_TAKEOVER"]
        assert res.matched_rules == ["R-ATO-03"]
        assert res.should_freeze is False
        assert res.used_default is False

        facts_decline = dict(facts_seq6, **{"event.amount": 50000})
        res2 = evaluate_rules(r2, facts_decline)
        assert res2.decision == "DECLINE"
        assert res2.reason_codes == ["ACCOUNT_TAKEOVER"]
        assert res2.matched_rules == ["R-ATO-02"]
        assert res2.should_freeze is True
        assert res2.used_default is False

        facts_decline_vel = dict(facts_seq6, **{"f.out_count_10m": 1})
        res3 = evaluate_rules(r2, facts_decline_vel)
        assert res3.decision == "DECLINE"
        assert res3.matched_rules == ["R-ATO-02"]
        assert res3.should_freeze is True


# ---------------------------------------------------------------------------
# 2. Evaluator §1.4 Strict JSON Typing & Edge Cases
# ---------------------------------------------------------------------------


class TestEvaluatorSection14Semantics:
    def test_is_missing_ignores_value(self) -> None:
        for val in (None, True, False, 0, "ignored", []):
            assert eval_condition(LeafCondition("f.mins_since_sim_swap", "is_missing", val), {}) is True
            assert eval_condition(LeafCondition("f.mins_since_sim_swap", "is_missing", val), {"f.mins_since_sim_swap": None}) is True
            assert eval_condition(LeafCondition("f.mins_since_sim_swap", "is_missing", val), {"f.mins_since_sim_swap": 0}) is False
            assert eval_condition(LeafCondition("f.mins_since_sim_swap", "is_missing", val), {"f.mins_since_sim_swap": False}) is False
            assert eval_condition(LeafCondition("f.mins_since_sim_swap", "is_missing", val), {"f.mins_since_sim_swap": ""}) is False

    def test_in_and_not_in_empty_and_mixed_type_arrays(self) -> None:
        # Missing / None -> ALWAYS False for both in and not_in (even with empty array!)
        for facts in ({}, {"event.merchant.country": None}):
            assert eval_condition(LeafCondition("event.merchant.country", "in", []), facts) is False
            assert eval_condition(LeafCondition("event.merchant.country", "not_in", []), facts) is False
            assert eval_condition(LeafCondition("event.merchant.country", "in", ["BD"]), facts) is False
            assert eval_condition(LeafCondition("event.merchant.country", "not_in", ["BD"]), facts) is False

        # Present fact with empty array []: in is False, not_in is True
        assert eval_condition(LeafCondition("event.merchant.country", "in", []), {"event.merchant.country": "BD"}) is False
        assert eval_condition(LeafCondition("event.merchant.country", "not_in", []), {"event.merchant.country": "BD"}) is True

        # Mixed-type array: element of a different type never equals the fact
        assert eval_condition(LeafCondition("event.merchant.country", "in", [1, "BD", True]), {"event.merchant.country": "BD"}) is True
        assert eval_condition(LeafCondition("event.merchant.country", "in", [1, "US", True]), {"event.merchant.country": "BD"}) is False
        assert eval_condition(LeafCondition("event.merchant.country", "not_in", [1, "US", True]), {"event.merchant.country": "BD"}) is True
        assert eval_condition(LeafCondition("event.merchant.country", "not_in", [1, "BD", True]), {"event.merchant.country": "BD"}) is False

        # Bool vs int inside in / not_in
        assert eval_condition(LeafCondition("counterparty.is_new", "in", [1, 0]), {"counterparty.is_new": True}) is False
        assert eval_condition(LeafCondition("counterparty.is_new", "not_in", [1, 0]), {"counterparty.is_new": True}) is True
        assert eval_condition(LeafCondition("event.amount", "in", [True, "1"]), {"event.amount": 1}) is False
        assert eval_condition(LeafCondition("event.amount", "not_in", [True, "1"]), {"event.amount": 1}) is True

    def test_contains_any_empty_string_empty_array_and_nfc_bangla(self) -> None:
        # Empty array -> False
        assert eval_condition(LeafCondition("event.memo", "contains_any", []), {"event.memo": "hello"}) is False
        # Empty string "" matches any present string
        assert eval_condition(LeafCondition("event.memo", "contains_any", [""]), {"event.memo": "hello"}) is True
        assert eval_condition(LeafCondition("event.memo", "contains_any", [""]), {"event.memo": ""}) is True
        # Missing/None -> False even with ""
        assert eval_condition(LeafCondition("event.memo", "contains_any", [""]), {}) is False
        assert eval_condition(LeafCondition("event.memo", "contains_any", [""]), {"event.memo": None}) is False

        # NFD decomposed vs NFC composed + case-insensitive
        nfd_haystack = "Urgent Cafe\u0301 Payment"
        nfc_needle = "caf\u00e9"
        assert eval_condition(LeafCondition("event.memo", "contains_any", [nfc_needle]), {"event.memo": nfd_haystack}) is True

        # Bangla Unicode substring (NFC normalized)
        assert eval_condition(LeafCondition("event.memo", "contains_any", ["লটারি", "জরুরি"]), {"event.memo": "আজকের জরুরি বিল"}) is True
        assert eval_condition(LeafCondition("event.memo", "contains_any", ["লটারি"]), {"event.memo": "সাধারণ ট্রান্সফার"}) is False

        # Non-string fact -> False
        assert eval_condition(LeafCondition("event.memo", "contains_any", ["123"]), {"event.memo": 123}) is False

    def test_bool_is_never_int_and_no_coercion(self) -> None:
        assert eval_condition(LeafCondition("event.amount", "eq", 1), {"event.amount": True}) is False
        assert eval_condition(LeafCondition("event.amount", "neq", 1), {"event.amount": True}) is False
        assert eval_condition(LeafCondition("event.amount", "gte", 1), {"event.amount": True}) is False
        assert eval_condition(LeafCondition("event.amount", "lte", 1), {"event.amount": False}) is False
        assert eval_condition(LeafCondition("event.amount", "gt", 0), {"event.amount": True}) is False
        assert eval_condition(LeafCondition("event.amount", "lt", 2), {"event.amount": True}) is False
        assert eval_condition(LeafCondition("counterparty.is_new", "eq", True), {"counterparty.is_new": 1}) is False
        assert eval_condition(LeafCondition("event.amount", "eq", 100), {"event.amount": "100"}) is False
        assert eval_condition(LeafCondition("event.amount", "neq", 100), {"event.amount": "100"}) is False
        assert eval_condition(LeafCondition("event.rail", "eq", "NPSB"), {"event.rail": "npsb"}) is False
        assert eval_condition(LeafCondition("event.rail", "neq", "NPSB"), {"event.rail": "npsb"}) is True

    def test_boolean_combinator_edge_cases(self) -> None:
        assert eval_condition(AllCondition(()), {}) is True
        assert eval_condition(AnyCondition(()), {}) is False
        assert eval_condition(NotCondition(AllCondition(())), {}) is False
        assert eval_condition(NotCondition(AnyCondition(())), {}) is True


# ---------------------------------------------------------------------------
# 3. §1.7 Spoken Conventions, Typed Mismatches, and Unknown Concepts
# ---------------------------------------------------------------------------


class TestSpokenConventionsAndUnknownConcepts:
    def test_typed_mismatch_rules_compile_and_evaluate_false(self) -> None:
        r1 = _compile_single(
            "If whether the payee is new equals the number 1, then hold it as ACCOUNT_TAKEOVER, and keep checking."
        )
        assert r1.condition == LeafCondition("counterparty.is_new", "eq", 1)
        assert eval_condition(r1.condition, {"counterparty.is_new": True}) is False
        assert eval_condition(r1.condition, {"counterparty.is_new": False}) is False

        r2 = _compile_single(
            'If the amount equals the string "7000", then hold it as ACCOUNT_TAKEOVER, and stop here.'
        )
        assert r2.condition == LeafCondition("event.amount", "eq", "7000")
        assert eval_condition(r2.condition, {"event.amount": 7000}) is False

    def test_unknown_concept_and_unsupported_window_compile_to_missing_fact(self) -> None:
        # Unknown concept ("risk score") -> NOT 422!
        r_risk = _compile_single(
            "If the risk score is 50 or more, then decline it as ACCOUNT_TAKEOVER, and stop here."
        )
        assert isinstance(r_risk.condition, LeafCondition)
        assert r_risk.condition.fact.startswith("unknown.")
        assert r_risk.condition.fact not in KEYWORD_REGISTRY
        assert r_risk.condition.op == "gte"
        assert r_risk.condition.value == 50
        assert eval_condition(r_risk.condition, {}) is False

        # Unknown concept under `not` -> evaluates True when missing!
        r_not_risk = _compile_single(
            "If it is not the case that the risk score is 80 or more, then approve it, and stop here."
        )
        assert isinstance(r_not_risk.condition, NotCondition)
        assert eval_condition(r_not_risk.condition, {}) is True

        # Unknown concept with `is missing or null` -> evaluates True!
        r_miss_risk = _compile_single(
            "If the credit score is missing or null, then hold it as ACCOUNT_TAKEOVER, and keep checking."
        )
        assert isinstance(r_miss_risk.condition, LeafCondition)
        assert r_miss_risk.condition.op == "is_missing"
        assert eval_condition(r_miss_risk.condition, {}) is True

        # Unsupported window (45 minutes for outgoing payments; allowed are 10,15,20,25,30,60) -> NOT 422!
        r_win = _compile_single(
            "If the account has sent 2 or more outgoing payments in the 45 minutes before this one, "
            "then hold it as MULE_ACTIVITY, and keep checking."
        )
        assert isinstance(r_win.condition, LeafCondition)
        assert r_win.condition.fact.startswith("unknown.")
        assert r_win.condition.op == "gte"
        assert r_win.condition.value == 2
        assert eval_condition(r_win.condition, {}) is False

        # Unknown direct keyword -> NOT 422!
        r_kw = _compile_single(
            "If f.unknown_feature_99m >= 1, then hold it as ACCOUNT_TAKEOVER, and stop here."
        )
        assert isinstance(r_kw.condition, LeafCondition)
        assert r_kw.condition.fact.startswith("unknown.")
        assert eval_condition(r_kw.condition, {}) is False

    def test_empty_groups_and_empty_lists_spoken_conventions(self) -> None:
        r_all = _compile_single(
            "If all of an empty list of conditions are met, which is always true, "
            "then approve it, and stop here."
        )
        assert r_all.condition == AllCondition(())
        assert eval_condition(r_all.condition, {}) is True

        r_any = _compile_single(
            "If any of an empty list of conditions is met, which is never true, "
            "then decline it as CARD_TESTING, and stop here."
        )
        assert r_any.condition == AnyCondition(())
        assert eval_condition(r_any.condition, {}) is False

        r_in_empty = _compile_single(
            "If the merchant's country is one of an empty list of values, which is never true, "
            "then hold it as CARD_TESTING, and keep checking."
        )
        assert r_in_empty.condition == LeafCondition("event.merchant.country", "in", [])
        assert eval_condition(r_in_empty.condition, {"event.merchant.country": "BD"}) is False

        r_notin_empty = _compile_single(
            "If the merchant's country is none of an empty list of values, which is always true when present, "
            "then hold it as CARD_TESTING, and keep checking."
        )
        assert r_notin_empty.condition == LeafCondition("event.merchant.country", "not_in", [])
        assert eval_condition(r_notin_empty.condition, {"event.merchant.country": "BD"}) is True
        assert eval_condition(r_notin_empty.condition, {}) is False

    def test_not_neq_is_missing_lists_and_contains_any_spoken(self) -> None:
        r_not_in_single = _compile_single(
            'If the merchant\'s country is none of these: "BD", then hold it as CARD_TESTING, and keep checking.'
        )
        assert r_not_in_single.condition == LeafCondition("event.merchant.country", "not_in", ["BD"])
        assert eval_condition(r_not_in_single.condition, {"event.merchant.country": "US"}) is True
        assert eval_condition(r_not_in_single.condition, {"event.merchant.country": "BD"}) is False

        r_neq = _compile_single(
            'If the transfer rail is something other than "BEFTN", then hold it as MULE_ACTIVITY, and keep checking.'
        )
        assert r_neq.condition == LeafCondition("event.rail", "neq", "BEFTN")

        r_contains = _compile_single(
            'If the memo contains any of these, ignoring case: "জরুরি", "OTP", "bonus", '
            "then hold it as SOCIAL_ENGINEERING_SCAM, and keep checking."
        )
        assert r_contains.condition == LeafCondition("event.memo", "contains_any", ["জরুরি", "OTP", "bonus"])

        r_missing = _compile_single(
            "If the customer's SIM swap is missing or null, then approve it, and stop here."
        )
        assert r_missing.condition == LeafCondition("f.mins_since_sim_swap", "is_missing", None)


# ---------------------------------------------------------------------------
# 4. All 8 Built-ins, Official event.* Fields, and Key f.* Features
# ---------------------------------------------------------------------------


class TestAllBuiltinsEventFieldsAndFeatures:
    def test_all_8_builtin_facts(self) -> None:
        cases = [
            (
                "If the account's available balance is less than 5000 Taka, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
                LeafCondition("account.balance", "lt", 5000),
            ),
            (
                "If the hour in Dhaka is 2 or less, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
                LeafCondition("txn.hour", "lte", 2),
            ),
            (
                "If the location does not match the customer's home, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
                LeafCondition("txn.geo_is_home", "eq", False),
            ),
            (
                "If the percentage of the customer's average monthly outgoing is 200 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
                LeafCondition("txn.amount_pct_of_monthly_avg", "gte", 200),
            ),
            (
                "If it's a transfer to a payee they have never paid before, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
                LeafCondition("counterparty.is_new", "eq", True),
            ),
            (
                "If days since first paid this payee is 7 or less, then hold it as MULE_ACTIVITY, and keep checking.",
                LeafCondition("counterparty.first_seen_days", "lte", 7),
            ),
            (
                "If analysts have confirmed this payee as a fraudster, then decline it as SOCIAL_ENGINEERING_SCAM, and stop here.",
                LeafCondition("counterparty.confirmed_fraud", "eq", True),
            ),
            (
                "If the beneficiary was added 30 minutes ago or less, then decline it as ACCOUNT_TAKEOVER, and stop here.",
                LeafCondition("counterparty.mins_since_beneficiary_add", "lte", 30),
            ),
        ]
        for text, expected in cases:
            rule = _compile_single(text)
            assert rule.condition == expected, f"Failed for: {text}"

    def test_official_event_fields_and_five_fraud_families(self) -> None:
        raw = _make_ruleset(
            [
                {
                    "id": "R-MULE-01",
                    "priority": 10,
                    "enabled": True,
                    "text": (
                        "If total outgoing amount in the 30 minutes before this event including this event is at least 100000 Taka, "
                        "and it's a transfer to a new payee, then decline it as mule activity, freeze the account, "
                        "and stop checking further rules."
                    ),
                },
                {
                    "id": "R-SCAM-01",
                    "priority": 20,
                    "enabled": True,
                    "text": (
                        "Hold it as a social engineering scam if the customer is elderly and "
                        'the memo contains "জরুরি", "OTP", or "invest bonus". Keep checking the rest.'
                    ),
                },
                {
                    "id": "R-CARD-01",
                    "priority": 30,
                    "enabled": True,
                    "text": (
                        "If it's an online card transaction and small card transactions in the 10 minutes before this one "
                        "is 3 or more, then decline it as card testing, and stop here."
                    ),
                },
                {
                    "id": "R-DORM-01",
                    "priority": 40,
                    "enabled": True,
                    "text": (
                        "If the customer has been dormant for 90 days or more and the amount is more than 20000 Taka, "
                        "then hold it as dormant reactivation, and continue checking."
                    ),
                },
                {
                    "id": "R-OK-01",
                    "priority": 50,
                    "enabled": True,
                    "text": "If event.amount <= 500 and txn.geo_is_home == true, then approve it, and stop checking.",
                },
            ]
        )
        compiled = compile_ruleset(raw)
        mule, scam, card, dorm, ok = compiled.rules

        assert mule.condition == AllCondition(
            (
                LeafCondition("f.out_sum_30m_inc", "gte", 100000),
                LeafCondition("counterparty.is_new", "eq", True),
            )
        )
        assert scam.condition == AllCondition(
            (
                LeafCondition("event.customer.segment", "eq", "ELDERLY"),
                LeafCondition("event.memo", "contains_any", ["জরুরি", "OTP", "invest bonus"]),
            )
        )
        assert card.condition == AllCondition(
            (
                LeafCondition("event.type", "eq", "CARD_TXN"),
                LeafCondition("event.entry_mode", "eq", "ONLINE"),
                LeafCondition("f.small_card_10m", "gte", 3),
            )
        )
        assert dorm.condition == AllCondition(
            (
                LeafCondition("event.customer.last_active_days", "gte", 90),
                LeafCondition("event.amount", "gt", 20000),
            )
        )
        assert ok.condition == AllCondition(
            (
                LeafCondition("event.amount", "lte", 500),
                LeafCondition("txn.geo_is_home", "eq", True),
            )
        )

    def test_key_temporal_features_mapping(self) -> None:
        feature_cases = [
            ("If outgoing payments in the 60 minutes before this one is 5 or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.out_cnt_60m"),
            ("If total outgoing amount in the 90 minutes before this one is at least 50000 Taka, then hold it as MULE_ACTIVITY, and keep checking.", "f.out_sum_90m"),
            ("If total outgoing amount in the 30 minutes before this one including this one is at least 50000 Taka, then hold it as MULE_ACTIVITY, and keep checking.", "f.out_sum_30m_inc"),
            ("If transfers to new payees in the 90 minutes before this one is 30000 Taka or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.", "f.out_new_sum_90m"),
            ("If failed logins in the 25 minutes before this event is 3 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.", "f.failed_25m"),
            ("If failed logins on this device in the 30 minutes before this event is 4 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.", "f.dev_fail_30m"),
            ("If card transactions in the 5 minutes before this one is 3 or more, then hold it as CARD_TESTING, and keep checking.", "f.card_cnt_5m"),
            ("If card transactions in the 10 minutes before this one is 4 or more, then hold it as CARD_TESTING, and keep checking.", "f.card_count_10m"),
            ("If card transactions in the 15 minutes before this one is 5 or more, then hold it as CARD_TESTING, and keep checking.", "f.card_txn_15m"),
            ("If card transactions in the 30 minutes before this one is 6 or more, then hold it as CARD_TESTING, and keep checking.", "f.card_30m"),
            ("If largest card transaction in the 30 minutes before this one is 10000 Taka or more, then hold it as CARD_TESTING, and keep checking.", "f.card_max_30m"),
            ("If largest card transaction in the 120 minutes before this one is 25000 Taka or more, then hold it as CARD_TESTING, and keep checking.", "f.card_max_120m"),
            ("If bill payments in the 20 minutes before this one is 3 or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.bills_20m"),
            ("If MFS cash-outs in the 10 minutes before this one is 2 or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.cashouts_10m"),
            ("If MFS cash-outs in the 60 minutes before this one is 4 or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.cash_count_60m"),
            ("If largest MFS cash-out in the 45 minutes before this one is 20000 Taka or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.cash_max_45m"),
            ("If distinct agents in the 90 minutes before this one is 3 or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.agents_90m"),
            ("If distinct senders to this payee in the 15 minutes before this one is 3 or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.senders_15m"),
            ("If distinct senders to this payee in the 30 minutes before this one is 4 or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.cp_senders_30m"),
            ("If distinct payers to this payee in the 60 minutes before this one is 5 or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.payers_60m"),
            ("If distinct senders to this payee in the 60 minutes including this one is 5 or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.senders_to_cp_60m"),
            ("If distinct customers on this device in the 60 minutes before this one is 3 or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.dev_people_60m"),
            ("If distinct devices in the 60 minutes before this one is 3 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.", "f.devices_60m"),
            ("If large transfers on this device in the 60 minutes before this one is 2 or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.dev_big_60m"),
            ("If largest transfer in the 60 minutes before this one is 40000 Taka or more, then hold it as MULE_ACTIVITY, and keep checking.", "f.tr_max_60m"),
            ('If the last transfer memo contains "bonus", then hold it as SOCIAL_ENGINEERING_SCAM, and keep checking.', "f.last_memo"),
            ('If the last outgoing payment memo contains "urgent", then hold it as SOCIAL_ENGINEERING_SCAM, and keep checking.', "f.last_out_memo"),
            ('If the last password reset method equals "SMS_OTP", then hold it as ACCOUNT_TAKEOVER, and keep checking.', "f.last_reset_method"),
            ("If the password was reset 20 minutes ago or less, then hold it as ACCOUNT_TAKEOVER, and keep checking.", "f.mins_since_reset"),
            ("If the device was changed 15 minutes ago or less, then hold it as ACCOUNT_TAKEOVER, and keep checking.", "f.mins_since_device_change"),
            ("If minutes since the last failed login is 10 or less, then hold it as ACCOUNT_TAKEOVER, and keep checking.", "f.mins_since_fail"),
            ("If minutes since the last successful login is 5 or less, then hold it as ACCOUNT_TAKEOVER, and keep checking.", "f.mins_since_login"),
            ("If minutes since the last outgoing payment is 5 or less, then hold it as MULE_ACTIVITY, and keep checking.", "f.mins_since_out"),
        ]
        for text, expected_kw in feature_cases:
            rule = _compile_single(text)
            assert isinstance(rule.condition, LeafCondition)
            assert rule.condition.fact == expected_kw, f"Expected {expected_kw}, got {rule.condition.fact} for: {text}"
            assert expected_kw in KEYWORD_REGISTRY

    def test_direct_keyword_expressions_and_boolean_combinators(self) -> None:
        raw = _make_ruleset(
            [
                {
                    "id": "R-DIRECT-1",
                    "priority": 10,
                    "enabled": True,
                    "text": (
                        'If (event.rail in ["NPSB", "RTGS"] or f.out_count_10m >= 2) '
                        "and not (txn.geo_is_home == true) and f.mins_since_sim_swap is not missing, "
                        "then hold it as ACCOUNT_TAKEOVER, and keep checking."
                    ),
                },
                {
                    "id": "R-NEITHER",
                    "priority": 20,
                    "enabled": True,
                    "text": (
                        "If neither counterparty.is_new == true nor counterparty.confirmed_fraud == true, "
                        "then approve it with no reason, and stop checking."
                    ),
                },
                {
                    "id": "R-ANY-HDR",
                    "priority": 30,
                    "enabled": True,
                    "text": (
                        "Decline it as MULE_ACTIVITY when any of the following: "
                        "f.payers_60m >= 5, f.senders_to_cp_60m >= 4, "
                        "counterparty.confirmed_fraud == true. Stop checking."
                    ),
                },
            ]
        )
        compiled = compile_ruleset(raw)
        r_direct, r_neither, r_any = compiled.rules

        assert eval_condition(
            r_direct.condition,
            {"event.rail": "NPSB", "f.out_count_10m": 0, "txn.geo_is_home": False, "f.mins_since_sim_swap": 12},
        )
        assert not eval_condition(
            r_direct.condition,
            {"event.rail": "NPSB", "f.out_count_10m": 0, "txn.geo_is_home": False, "f.mins_since_sim_swap": None},
        )

        assert eval_condition(r_neither.condition, {"counterparty.is_new": False, "counterparty.confirmed_fraud": False})
        assert not eval_condition(r_neither.condition, {"counterparty.is_new": True, "counterparty.confirmed_fraud": False})

        assert eval_condition(
            r_any.condition,
            {"f.payers_60m": 1, "f.senders_to_cp_60m": 4, "counterparty.confirmed_fraud": False},
        )

    def test_sorting_by_priority_then_code_point(self) -> None:
        raw = _make_ruleset(
            [
                {"id": "R-a", "priority": 10, "enabled": True, "text": "If event.amount > 10, then approve it, and keep checking."},
                {"id": "R-B", "priority": 10, "enabled": True, "text": "If event.amount > 10, then approve it, and keep checking."},
                {"id": "R-1", "priority": 5, "enabled": True, "text": "If event.amount > 10, then approve it, and keep checking."},
            ]
        )
        compiled = compile_ruleset(raw)
        assert [r.id for r in compiled.rules] == ["R-1", "R-B", "R-a"]

    def test_compiler_cache_returns_identical_ast(self) -> None:
        clear_compiler_cache()
        text = "If f.out_count_10m >= 1, then hold it as ACCOUNT_TAKEOVER, and stop checking."
        rs1 = compile_ruleset(_make_ruleset([{"id": "R1", "priority": 1, "enabled": True, "text": text}]))
        rs2 = compile_ruleset(_make_ruleset([{"id": "R2", "priority": 2, "enabled": True, "text": text}]))
        assert rs1.rules[0].condition is rs2.rules[0].condition


# ---------------------------------------------------------------------------
# 5. Multi-Rule Policy, Stop Flag, Disabled Rules, and Defaults
# ---------------------------------------------------------------------------


class TestPolicyAndMultiRuleEvaluation:
    def _rule(
        self,
        rid: str,
        priority: int,
        decision: str,
        reason: str,
        freeze: bool = False,
        stop: bool = False,
        enabled: bool = True,
    ) -> CompiledRule:
        return CompiledRule(
            id=rid,
            priority=priority,
            enabled=enabled,
            text="synthetic",
            condition=LeafCondition("event.amount", "gte", 100),
            outcome=RuleOutcome(decision=decision, reason=reason, freeze=freeze),
            stop=stop,
            referenced_facts=("event.amount",),
        )

    def test_precedence_and_reason_dedup_order(self) -> None:
        r1 = self._rule("R1", 10, "HOLD", "MULE_ACTIVITY", freeze=True, stop=False)
        r2 = self._rule("R2", 20, "APPROVE", "NONE", freeze=False, stop=False)
        r3 = self._rule("R3", 30, "DECLINE", "ACCOUNT_TAKEOVER", freeze=False, stop=False)
        r4 = self._rule("R4", 40, "HOLD", "MULE_ACTIVITY", freeze=False, stop=False)

        decision, reasons, should_freeze = combine_matched_outcomes([r1, r2, r3, r4])
        assert decision == "DECLINE"
        assert reasons == ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]
        assert should_freeze is False

    def test_freeze_true_only_when_decline_rule_freezes(self) -> None:
        r1 = self._rule("R1", 10, "HOLD", "MULE_ACTIVITY", freeze=False, stop=False)
        r2 = self._rule("R2", 20, "DECLINE", "ACCOUNT_TAKEOVER", freeze=True, stop=False)
        decision, reasons, should_freeze = combine_matched_outcomes([r1, r2])
        assert decision == "DECLINE"
        assert reasons == ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]
        assert should_freeze is True

    def test_all_none_reasons_returns_none(self) -> None:
        r1 = self._rule("R1", 10, "APPROVE", "NONE", stop=False)
        r2 = self._rule("R2", 20, "APPROVE", "NONE", stop=False)
        decision, reasons, should_freeze = combine_matched_outcomes([r1, r2])
        assert decision == "APPROVE"
        assert reasons == ["NONE"]
        assert should_freeze is False

    def test_disabled_rules_and_stop_short_circuit(self) -> None:
        rs = CompiledRuleset(
            version="R-1",
            default_decision="APPROVE",
            default_reason="NONE",
            rules=(
                self._rule("R1", 10, "DECLINE", "CARD_TESTING", freeze=True, stop=True, enabled=False),
                self._rule("R2", 20, "HOLD", "ACCOUNT_TAKEOVER", stop=False, enabled=True),
                self._rule("R3", 30, "DECLINE", "MULE_ACTIVITY", freeze=True, stop=True, enabled=True),
                self._rule("R4", 40, "HOLD", "SOCIAL_ENGINEERING_SCAM", stop=False, enabled=True),
            ),
        )
        res = evaluate_rules(rs, {"event.amount": 500})
        assert res.decision == "DECLINE"
        assert res.matched_rules == ["R2", "R3"]
        assert res.reason_codes == ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY"]
        assert res.should_freeze is True
        assert res.used_default is False

    def test_none_ruleset_and_no_match_defaults(self) -> None:
        res_none = evaluate_rules(None, {"event.amount": 100}, "APPROVE", "NONE")
        assert res_none.decision == "APPROVE"
        assert res_none.reason_codes == ["NONE"]
        assert res_none.matched_rules == []
        assert res_none.should_freeze is False
        assert res_none.used_default is True

        rs = CompiledRuleset(
            version="R-1",
            default_decision="HOLD",
            default_reason="ACCOUNT_TAKEOVER",
            rules=(self._rule("R1", 10, "DECLINE", "CARD_TESTING"),),
        )
        res_no_match = evaluate_rules(rs, {"event.amount": 50})
        assert res_no_match.decision == "HOLD"
        assert res_no_match.reason_codes == ["ACCOUNT_TAKEOVER"]
        assert res_no_match.used_default is True


# ---------------------------------------------------------------------------
# 6. CompilationError Negative Tests (genuine malformed rules only)
# ---------------------------------------------------------------------------


class TestCompilationErrors:
    @pytest.mark.parametrize(
        "bad_ruleset",
        [
            "not-a-dict",
            {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
            {"version": "R-1", "default": {"decision": "BAD", "reason": "NONE"}, "rules": []},
            {"version": "R-1", "default": {"decision": "APPROVE", "reason": "BAD"}, "rules": []},
            {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": "nope"},
            _make_ruleset([{"id": "R1", "priority": True, "enabled": True, "text": "If event.amount > 1, then approve it, and stop here."}]),
            _make_ruleset([{"id": "R1", "priority": 10, "enabled": "yes", "text": "If event.amount > 1, then approve it, and stop here."}]),
            _make_ruleset([
                {"id": "DUP", "priority": 10, "enabled": True, "text": "If event.amount > 1, then approve it, and stop here."},
                {"id": "DUP", "priority": 20, "enabled": True, "text": "If event.amount > 2, then approve it, and stop here."},
            ]),
        ],
    )
    def test_invalid_ruleset_structure_raises_422(self, bad_ruleset: object) -> None:
        with pytest.raises(CompilationError) as exc:
            compile_ruleset(bad_ruleset)  # type: ignore[arg-type]
        assert exc.value.status_code == 422
        assert exc.value.code == "COMPILATION_FAILED"

    @pytest.mark.parametrize(
        "bad_text",
        [
            # Missing stop directive
            "If event.amount >= 50000, then decline it as ACCOUNT_TAKEOVER.",
            # Conflicting stop directives
            "If event.amount >= 50000, then decline it as ACCOUNT_TAKEOVER, stop here, and keep checking.",
            # Missing decision
            "If event.amount >= 50000, then ACCOUNT_TAKEOVER, and stop here.",
            # Missing reason on DECLINE
            "If event.amount >= 50000, then decline it, and stop here.",
            # Unparseable condition gibberish (no predicate/operator structure)
            "If the moon is made of cheese, then decline it as account takeover, and stop here.",
            # Exceeds MAX_AST_DEPTH (11 nested NOTs + leaf = depth 12 > 10)
            "If " + ("not (" * (MAX_AST_DEPTH + 1)) + "event.amount >= 100" + (")" * (MAX_AST_DEPTH + 1)) + ", then hold it as ACCOUNT_TAKEOVER, and stop here.",
        ],
    )
    def test_invalid_rule_text_raises_422(self, bad_text: str) -> None:
        raw = _make_ruleset([{"id": "R-BAD", "priority": 10, "enabled": True, "text": bad_text}])
        with pytest.raises(CompilationError) as exc:
            compile_ruleset(raw)
        assert exc.value.status_code == 422
        assert exc.value.code == "COMPILATION_FAILED"


# ---------------------------------------------------------------------------
# 7. Exhaustive §1.7 & §2 Stress Suite (All 49 f.*, All 8 Built-ins, Key event.*,
#    Age Bands, Compound Noun-Phrase ORs, Negative Numbers, Typed Mismatches, Empty Groups)
# ---------------------------------------------------------------------------

_ALL_49_FEATURE_STRESS_CASES: list[tuple[str, str, str, object]] = [
    # (rule_text, expected_fact, expected_op, expected_value)
    # 1. f.agents_90m
    (
        "If the number of different MFS agents in the 90 minutes before this one is 3 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.agents_90m",
        "gte",
        3,
    ),
    # 2. f.bills_20m
    (
        "If bill payments in the 20 minutes before this one is 4 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.bills_20m",
        "gte",
        4,
    ),
    # 3. f.card_30m
    (
        "If card payments in the 30 minutes before this one is 6 or more, then hold it as CARD_TESTING, and keep checking.",
        "f.card_30m",
        "gte",
        6,
    ),
    # 4. f.card_cnt_5m
    (
        "If card payments in the 5 minutes before this one is 3 or more, then hold it as CARD_TESTING, and keep checking.",
        "f.card_cnt_5m",
        "gte",
        3,
    ),
    # 5. f.card_count_10m
    (
        "If card payments in the 10 minutes before this one is 5 or more, then hold it as CARD_TESTING, and keep checking.",
        "f.card_count_10m",
        "gte",
        5,
    ),
    # 6. f.card_max_120m
    (
        "If the largest earlier card payment amount in the 120 minutes is 25000 Taka or more, then hold it as CARD_TESTING, and keep checking.",
        "f.card_max_120m",
        "gte",
        25000,
    ),
    # 7. f.card_max_30m
    (
        "If the largest earlier card transaction amount in the 30 minutes before this one is at least 10000 Taka, then hold it as CARD_TESTING, and keep checking.",
        "f.card_max_30m",
        "gte",
        10000,
    ),
    # 8. f.card_txn_15m
    (
        "If card transactions in the 15 minutes before this one is 4 or more, then hold it as CARD_TESTING, and keep checking.",
        "f.card_txn_15m",
        "gte",
        4,
    ),
    # 9. f.cash_count_60m
    (
        "If MFS cash-outs in the 60 minutes before this one is 4 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.cash_count_60m",
        "gte",
        4,
    ),
    # 10. f.cash_max_45m
    (
        "If the largest earlier MFS cash-out amount in the 45 minutes before this one is 20000 Taka or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.cash_max_45m",
        "gte",
        20000,
    ),
    # 11. f.cashouts_10m
    (
        "If MFS cash-outs in the 10 minutes before this one is 2 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.cashouts_10m",
        "gte",
        2,
    ),
    # 12. f.cp_senders_30m
    (
        "If the number of different accounts sending to the same payee in the 30 minutes is 4 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.cp_senders_30m",
        "gte",
        4,
    ),
    # 13. f.cust_amt_60m (Bug 1 + Bug 10)
    (
        "If the sum of amounts over earlier transfers or logins of the same customer in the 60 minutes is at least 75000 Taka, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.cust_amt_60m",
        "gte",
        75000,
    ),
    # 14. f.dev_big_60m (Bug 1 + Bug 11 — must extract K=2, NOT 10000!)
    (
        "If the same device has 2 or more transfers or MFS cash-outs of at least 10000 Taka in the 60 minutes, then decline it as MULE_ACTIVITY, and stop here.",
        "f.dev_big_60m",
        "gte",
        2,
    ),
    # 15. f.dev_fail_30m (Bug 4 — "of the same device")
    (
        "If failed logins of the same device in the 30 minutes is 3 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.dev_fail_30m",
        "gte",
        3,
    ),
    # 16. f.dev_people_60m (Bug 1 + Bug 12)
    (
        "If the number of different customers using the same device for logins or transfers in the 60 minutes is 3 or more, then decline it as MULE_ACTIVITY, and stop here.",
        "f.dev_people_60m",
        "gte",
        3,
    ),
    # 17. f.devices_60m
    (
        "If the number of different devices in the 60 minutes before this one is 3 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.devices_60m",
        "gte",
        3,
    ),
    # 18. f.failed_25m
    (
        "If failed logins in the 25 minutes before this event is 3 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.failed_25m",
        "gte",
        3,
    ),
    # 19. f.failed_logins_20m
    (
        "If failed logins in the 20 minutes before this event is 2 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.failed_logins_20m",
        "gte",
        2,
    ),
    # 20. f.failed_logins_30m
    (
        "If failed logins in the 30 minutes before this event is 4 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.failed_logins_30m",
        "gte",
        4,
    ),
    # 21. f.failed_logins_45m
    (
        "If failed logins in the 45 minutes before this event is 2 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.failed_logins_45m",
        "gte",
        2,
    ),
    # 22. f.failed_logins_60m
    (
        "If failed logins in the 60 minutes before this event is 5 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.failed_logins_60m",
        "gte",
        5,
    ),
    # 23. f.last_memo (Bug 7)
    (
        'If the memo of the latest earlier transfer contains "bonus", then hold it as SOCIAL_ENGINEERING_SCAM, and keep checking.',
        "f.last_memo",
        "contains_any",
        ["bonus"],
    ),
    # 24. f.last_out_memo (Bug 1 + Bug 8)
    (
        'If the memo of the latest earlier transfer or MFS cash-out contains "urgent", then hold it as SOCIAL_ENGINEERING_SCAM, and keep checking.',
        "f.last_out_memo",
        "contains_any",
        ["urgent"],
    ),
    # 25. f.last_reset_method (Bug 9)
    (
        'If the method of the latest earlier password reset equals "SMS_OTP", then hold it as ACCOUNT_TAKEOVER, and keep checking.',
        "f.last_reset_method",
        "eq",
        "SMS_OTP",
    ),
    # 26. f.mins_since_device_change
    (
        "If the device was changed 15 minutes ago or less, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.mins_since_device_change",
        "lte",
        15,
    ),
    # 27. f.mins_since_fail
    (
        "If minutes since the latest earlier failed login is 10 or less, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.mins_since_fail",
        "lte",
        10,
    ),
    # 28. f.mins_since_login
    (
        "If minutes since the latest earlier successful login is 5 or less, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.mins_since_login",
        "lte",
        5,
    ),
    # 29. f.mins_since_out
    (
        "If minutes since the latest earlier outgoing payment is 5 or less, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.mins_since_out",
        "lte",
        5,
    ),
    # 30. f.mins_since_reset
    (
        "If the password was reset 20 minutes ago or less, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.mins_since_reset",
        "lte",
        20,
    ),
    # 31. f.mins_since_sim_swap
    (
        "If the SIM was swapped 60 minutes ago or less, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.mins_since_sim_swap",
        "lte",
        60,
    ),
    # 32. f.new_device (Bug 5)
    (
        'If the new device of the latest earlier device change equals "DEV-99", then hold it as ACCOUNT_TAKEOVER, and keep checking.',
        "f.new_device",
        "eq",
        "DEV-99",
    ),
    # 33. f.out_cnt_60m
    (
        "If outgoing payments in the 60 minutes before this one is 5 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.out_cnt_60m",
        "gte",
        5,
    ),
    # 34. f.out_count_10m
    (
        "If outgoing payments in the 10 minutes before this one is 1 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.out_count_10m",
        "gte",
        1,
    ),
    # 35. f.out_count_15m
    (
        "If outgoing payments in the 15 minutes before this one is 2 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.out_count_15m",
        "gte",
        2,
    ),
    # 36. f.out_count_20m
    (
        "If outgoing payments in the 20 minutes before this one is 3 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.out_count_20m",
        "gte",
        3,
    ),
    # 37. f.out_count_25m
    (
        "If outgoing payments in the 25 minutes before this one is 4 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.out_count_25m",
        "gte",
        4,
    ),
    # 38. f.out_count_30m
    (
        "If outgoing payments in the 30 minutes before this one is 5 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.out_count_30m",
        "gte",
        5,
    ),
    # 39. f.out_new_sum_90m (Bug 12 — "of the same account to new payees")
    (
        "If the sum of earlier transfers of the same account to new payees in the 90 minutes is at least 30000 Taka, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.out_new_sum_90m",
        "gte",
        30000,
    ),
    # 40. f.out_sum_15m
    (
        "If total outgoing amount in the 15 minutes before this one is at least 20000 Taka, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.out_sum_15m",
        "gte",
        20000,
    ),
    # 41. f.out_sum_30m
    (
        "If total outgoing amount in the 30 minutes before this one is at least 40000 Taka, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.out_sum_30m",
        "gte",
        40000,
    ),
    # 42. f.out_sum_30m_inc
    (
        "If total outgoing amount in the 30 minutes before this one including this one is at least 50000 Taka, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.out_sum_30m_inc",
        "gte",
        50000,
    ),
    # 43. f.out_sum_60m
    (
        "If total outgoing amount in the 60 minutes before this one is at least 60000 Taka, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.out_sum_60m",
        "gte",
        60000,
    ),
    # 44. f.out_sum_90m
    (
        "If total outgoing amount in the 90 minutes before this one is at least 80000 Taka, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.out_sum_90m",
        "gte",
        80000,
    ),
    # 45. f.payers_60m
    (
        "If distinct payers to this payee in the 60 minutes before this one is 5 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.payers_60m",
        "gte",
        5,
    ),
    # 46. f.senders_15m
    (
        "If distinct senders to this payee in the 15 minutes before this one is 3 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.senders_15m",
        "gte",
        3,
    ),
    # 47. f.senders_to_cp_60m
    (
        "If distinct senders to this payee in the 60 minutes including this one is 5 or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.senders_to_cp_60m",
        "gte",
        5,
    ),
    # 48. f.small_card_10m (Bug 3 — "of at most 100 Taka", must extract 3, NOT 100!)
    (
        "If the card has 3 or more card payments of at most 100 Taka in the 10 minutes, then decline it as CARD_TESTING, and stop here.",
        "f.small_card_10m",
        "gte",
        3,
    ),
    # 49. f.tr_max_60m (Bug 6 — "largest earlier transfer amount" vs event.amount)
    (
        "If the largest earlier transfer amount in the 60 minutes is 40000 Taka or more, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.tr_max_60m",
        "gte",
        40000,
    ),
]

_EXTRA_BUG_AND_EDGE_STRESS_CASES: list[tuple[str, str, str, object]] = [
    # All 8 built-ins
    (
        "If the account's available balance is less than 5000 Taka, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "account.balance",
        "lt",
        5000,
    ),
    (
        "If the hour in Dhaka is 2 or less, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "txn.hour",
        "lte",
        2,
    ),
    (
        "If the location does not match the customer's home, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "txn.geo_is_home",
        "eq",
        False,
    ),
    (
        "If the percentage of the customer's average monthly outgoing is 200 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "txn.amount_pct_of_monthly_avg",
        "gte",
        200,
    ),
    (
        "If it's a transfer to a new payee, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "counterparty.is_new",
        "eq",
        True,
    ),
    (
        "If days since first paid this payee is 7 or less, then hold it as MULE_ACTIVITY, and keep checking.",
        "counterparty.first_seen_days",
        "lte",
        7,
    ),
    (
        "If analysts have confirmed this payee as a fraudster, then decline it as SOCIAL_ENGINEERING_SCAM, and stop here.",
        "counterparty.confirmed_fraud",
        "eq",
        True,
    ),
    (
        "If the beneficiary was added 30 minutes ago or less, then decline it as ACCOUNT_TAKEOVER, and stop here.",
        "counterparty.mins_since_beneficiary_add",
        "lte",
        30,
    ),
    # Bug 2: event.customer.age_band plain-English forms (§1.7 p. 7)
    (
        "If the customer is aged 60 or more, then hold it as SOCIAL_ENGINEERING_SCAM, and keep checking.",
        "event.customer.age_band",
        "eq",
        "60+",
    ),
    (
        "If aged 18 to 25, then hold it as CARD_TESTING, and keep checking.",
        "event.customer.age_band",
        "eq",
        "18-25",
    ),
    (
        "If the customer is aged 26 to 35, then hold it as MULE_ACTIVITY, and keep checking.",
        "event.customer.age_band",
        "eq",
        "26-35",
    ),
    (
        "If the customer is aged 36 to 45, then hold it as MULE_ACTIVITY, and keep checking.",
        "event.customer.age_band",
        "eq",
        "36-45",
    ),
    (
        "If the customer is aged 46 to 59, then hold it as MULE_ACTIVITY, and keep checking.",
        "event.customer.age_band",
        "eq",
        "46-59",
    ),
    # Bug 3 alternate phrasing ("100 Taka or less" with "at least 4")
    (
        "If the card has at least 4 card payments of 100 Taka or less in the 10 minutes before this one, then decline it as CARD_TESTING, and stop here.",
        "f.small_card_10m",
        "gte",
        4,
    ),
    # Bug 4 alternate phrasing ("from the same device")
    (
        "If failed logins from the same device in the 30 minutes is 5 or more, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.dev_fail_30m",
        "gte",
        5,
    ),
    # Bug 5 alternate phrasings ("from the latest device change", "latest device change's new device")
    (
        'If the new device from the latest device change equals "DEV-42", then hold it as ACCOUNT_TAKEOVER, and keep checking.',
        "f.new_device",
        "eq",
        "DEV-42",
    ),
    (
        'If the latest device change\'s new device equals "DEV-77", then hold it as ACCOUNT_TAKEOVER, and keep checking.',
        "f.new_device",
        "eq",
        "DEV-77",
    ),
    # Bug 6 alternate phrasing ("largest event.amount among earlier transfers")
    (
        "If the largest event.amount among earlier transfers of the same account in the 60 minutes is at least 55000, then hold it as MULE_ACTIVITY, and keep checking.",
        "f.tr_max_60m",
        "gte",
        55000,
    ),
    # Bug 7 alternate phrasing ("latest earlier transfer's memo")
    (
        'If the latest earlier transfer\'s memo contains "lottery", then hold it as SOCIAL_ENGINEERING_SCAM, and keep checking.',
        "f.last_memo",
        "contains_any",
        ["lottery"],
    ),
    # Bug 8 alternate phrasing ("latest outgoing memo")
    (
        'If the latest outgoing memo contains "otp", then hold it as SOCIAL_ENGINEERING_SCAM, and keep checking.',
        "f.last_out_memo",
        "contains_any",
        ["otp"],
    ),
    # Bug 9 alternate phrasing ("latest password reset method")
    (
        'If the latest password reset method equals "EMAIL", then hold it as ACCOUNT_TAKEOVER, and keep checking.',
        "f.last_reset_method",
        "eq",
        "EMAIL",
    ),
    # Bug 11 alternate phrasing (comma-formatted 10,000 + "at least 3")
    (
        "If the same device has at least 3 transfers or MFS cash-outs of at least 10,000 Taka in the 60 minutes, then decline it as MULE_ACTIVITY, and stop here.",
        "f.dev_big_60m",
        "gte",
        3,
    ),
    # Bug 12 alternate phrasing ("whose first_seen is missing or null ... 90 minutes")
    (
        "If the sum of earlier transfers of the same account whose first_seen is missing or null in the 90 minutes is at least 25000 Taka, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "f.out_new_sum_90m",
        "gte",
        25000,
    ),
    # Negative numbers
    (
        "If the account's available balance is less than -500 Taka, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "account.balance",
        "lt",
        -500,
    ),
    (
        "If event.amount >= -10, then approve it, and stop here.",
        "event.amount",
        "gte",
        -10,
    ),
    # Typed mismatches (§1.7)
    (
        "If whether the payee is new equals the number 1, then hold it as ACCOUNT_TAKEOVER, and keep checking.",
        "counterparty.is_new",
        "eq",
        1,
    ),
    (
        'If the amount equals the string "7000", then hold it as ACCOUNT_TAKEOVER, and stop here.',
        "event.amount",
        "eq",
        "7000",
    ),
]


class TestOfficialRuleLanguageStressSuite:
    def test_stress_suite_covers_all_49_features_and_all_8_builtins(self) -> None:
        covered_features = {fact for _, fact, _, _ in _ALL_49_FEATURE_STRESS_CASES}
        expected_features = {spec.keyword for spec in FEATURE_SPECS}
        assert len(expected_features) == 49
        assert covered_features == expected_features

        covered_builtins = {fact for _, fact, _, _ in _EXTRA_BUG_AND_EDGE_STRESS_CASES}
        expected_builtins = {spec.keyword for spec in BUILTIN_FACT_SPECS}
        assert len(expected_builtins) == 8
        assert expected_builtins.issubset(covered_builtins)

    @pytest.mark.parametrize(
        "text,expected_fact,expected_op,expected_value",
        _ALL_49_FEATURE_STRESS_CASES + _EXTRA_BUG_AND_EDGE_STRESS_CASES,
        ids=[
            f"{i + 1:02d}_{fact}_{op}"
            for i, (_, fact, op, _) in enumerate(
                _ALL_49_FEATURE_STRESS_CASES + _EXTRA_BUG_AND_EDGE_STRESS_CASES
            )
        ],
    )
    def test_compile_all_49_features_builtins_and_bug_fixes(
        self,
        text: str,
        expected_fact: str,
        expected_op: str,
        expected_value: object,
    ) -> None:
        rule = _compile_single(text)
        assert expected_fact in rule.referenced_facts, (
            f"Expected {expected_fact!r} in referenced_facts {rule.referenced_facts!r} for: {text}"
        )
        assert not any(f.startswith("unknown.") for f in rule.referenced_facts), (
            f"Unexpected unknown.* in referenced_facts {rule.referenced_facts!r} for: {text}"
        )
        assert rule.condition == LeafCondition(expected_fact, expected_op, expected_value), (  # type: ignore[arg-type]
            f"Got {rule.condition!r} for: {text}"
        )

    def test_compound_or_noun_phrases_combined_with_real_boolean_or(self) -> None:
        rule = _compile_single(
            "If the same device has 2 or more transfers or MFS cash-outs of at least 10000 Taka in the 60 minutes "
            "or the number of different customers using the same device for logins or transfers in the 60 minutes is 3 or more, "
            "then decline it as MULE_ACTIVITY, and stop here."
        )
        assert rule.condition == AnyCondition(
            (
                LeafCondition("f.dev_big_60m", "gte", 2),
                LeafCondition("f.dev_people_60m", "gte", 3),
            )
        )
        assert rule.referenced_facts == ("f.dev_big_60m", "f.dev_people_60m")

    def test_empty_all_condition(self) -> None:
        rule = _compile_single(
            "If all of an empty list of conditions are met, which is always true, then approve it, and stop here."
        )
        assert rule.condition == AllCondition(())
        assert rule.referenced_facts == ()
        assert eval_condition(rule.condition, {}) is True
