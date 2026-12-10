"""Comprehensive unit tests for Night Watch rule compiler, evaluator, and policy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.rules.ast_schema import (
    MAX_AST_DEPTH,
    AllCondition,
    AnyCondition,
    CompiledRule,
    CompiledRuleset,
    LeafCondition,
    NotCondition,
    RuleOutcome,
    ast_depth,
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


# ---------------------------------------------------------------------------
# 1. Night 0 Official Fixture Rules
# ---------------------------------------------------------------------------


class TestNight0Rules:
    def test_compile_night0_r1_and_r2_from_fixture(self) -> None:
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        r1_raw = fixture["deliveries"][0]["event"]["config"]["rules"]
        r2_raw = fixture["deliveries"][4]["event"]["rules"]

        r1 = compile_ruleset(r1_raw)
        r2 = compile_ruleset(r2_raw)

        assert r1.version == "R-1"
        assert len(r1.rules) == 1
        ato2_r1 = r1.rules[0]
        assert ato2_r1.id == "R-ATO-02"
        assert ato2_r1.priority == 10
        assert ato2_r1.outcome == RuleOutcome("DECLINE", "ACCOUNT_TAKEOVER", freeze=True)
        assert ato2_r1.stop is True
        assert ato2_r1.referenced_facts == (
            "f.mins_since_sim_swap",
            "event.type",
            "counterparty.is_new",
            "event.amount",
            "f.out_count_10m",
        )

        assert r2.version == "R-2"
        assert [r.id for r in r2.rules] == ["R-ATO-02", "R-ATO-03"]
        ato2_r2, ato3_r2 = r2.rules

        # R-ATO-02 in R-1 and R-2 compile to the exact same canonical AST!
        assert ato2_r2.condition == ato2_r1.condition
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
            "event.type",
            "counterparty.is_new",
            "event.amount",
            "f.out_count_10m",
            "f.failed_logins_45m",
        ]

    def test_evaluate_night0_seq6_facts(self) -> None:
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        r2 = compile_ruleset(fixture["deliveries"][4]["event"]["rules"])

        # Night 0 seq 6 exact facts: amount=15000, out_count_10m=0 -> R-ATO-02 false, R-ATO-03 true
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

        # Trigger R-ATO-02 via amount >= 50000 -> stops before R-ATO-03
        facts_decline = dict(facts_seq6, **{"event.amount": 50000})
        res2 = evaluate_rules(r2, facts_decline)
        assert res2.decision == "DECLINE"
        assert res2.reason_codes == ["ACCOUNT_TAKEOVER"]
        assert res2.matched_rules == ["R-ATO-02"]
        assert res2.should_freeze is True
        assert res2.used_default is False

        # Trigger R-ATO-02 via out_count_10m >= 1 -> stops before R-ATO-03
        facts_decline_vel = dict(facts_seq6, **{"f.out_count_10m": 1})
        res3 = evaluate_rules(r2, facts_decline_vel)
        assert res3.decision == "DECLINE"
        assert res3.matched_rules == ["R-ATO-02"]
        assert res3.should_freeze is True


# ---------------------------------------------------------------------------
# 2. Rich Constrained-English & Direct Keyword Compilation
# ---------------------------------------------------------------------------


class TestCompilerPatterns:
    def test_all_five_fraud_families_and_none(self) -> None:
        raw = _make_ruleset(
            [
                {
                    "id": "R-MULE-01",
                    "priority": 10,
                    "enabled": True,
                    "text": (
                        "If total incoming amount in the 30 minutes before this event is at least 100000 Taka, "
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
                    "text": "If event.amount <= 500 and geo.is_home == true, then approve it, and stop checking.",
                },
            ]
        )
        compiled = compile_ruleset(raw)
        assert [r.id for r in compiled.rules] == [
            "R-MULE-01",
            "R-SCAM-01",
            "R-CARD-01",
            "R-DORM-01",
            "R-OK-01",
        ]

        # Verify MULE rule
        mule = compiled.rules[0]
        assert mule.outcome == RuleOutcome("DECLINE", "MULE_ACTIVITY", freeze=True)
        assert mule.stop is True
        assert eval_condition(
            mule.condition,
            {"f.in_sum_30m": 100000, "event.type": "TRANSFER", "counterparty.is_new": True},
        )

        # Verify SCAM rule with Bangla & case preservation in AST + NFC case-insensitive match
        scam = compiled.rules[1]
        assert scam.outcome == RuleOutcome("HOLD", "SOCIAL_ENGINEERING_SCAM", freeze=False)
        assert scam.stop is False
        assert eval_condition(
            scam.condition,
            {"customer.segment": "ELDERLY", "event.memo": "এটা জরুরি পাঠাও"},
        )
        assert eval_condition(
            scam.condition,
            {"customer.segment": "ELDERLY", "event.memo": "please send otp now"},
        )

        # Verify CARD_TESTING rule
        card = compiled.rules[2]
        assert card.outcome == RuleOutcome("DECLINE", "CARD_TESTING", freeze=False)
        assert eval_condition(
            card.condition,
            {"event.type": "CARD_TXN", "event.entry_mode": "ONLINE", "f.card_small_count_10m": 3},
        )

        # Verify DORMANT_REACTIVATION rule
        dorm = compiled.rules[3]
        assert dorm.outcome == RuleOutcome("HOLD", "DORMANT_REACTIVATION", freeze=False)
        assert eval_condition(
            dorm.condition,
            {"customer.last_active_days": 90, "event.amount": 20001},
        )

        # Verify APPROVE rule
        ok = compiled.rules[4]
        assert ok.outcome == RuleOutcome("APPROVE", "NONE", freeze=False)
        assert ok.stop is True

    def test_direct_keyword_expressions_and_boolean_combinators(self) -> None:
        raw = _make_ruleset(
            [
                {
                    "id": "R-DIRECT-1",
                    "priority": 10,
                    "enabled": True,
                    "text": (
                        'If (event.rail in ["NPSB", "RTGS"] or f.out_count_10m >= 2) '
                        "and not (geo.is_home == true) and f.mins_since_sim_swap is not missing, "
                        "then hold it as ACCOUNT_TAKEOVER, and keep checking."
                    ),
                },
                {
                    "id": "R-NEITHER",
                    "priority": 20,
                    "enabled": True,
                    "text": (
                        "If neither device.is_new == true nor geo.mismatch == true, "
                        "then approve it with no reason, and stop checking."
                    ),
                },
                {
                    "id": "R-ANY-HDR",
                    "priority": 30,
                    "enabled": True,
                    "text": (
                        "Decline it as MULE_ACTIVITY when any of the following: "
                        "f.distinct_payees_60m >= 5, f.distinct_senders_to_payee_60m >= 4, "
                        'counterparty.confirmed_fraud == true. Stop checking.'
                    ),
                },
            ]
        )
        compiled = compile_ruleset(raw)
        r_direct, r_neither, r_any = compiled.rules

        assert eval_condition(
            r_direct.condition,
            {"event.rail": "NPSB", "f.out_count_10m": 0, "geo.is_home": False, "f.mins_since_sim_swap": 12},
        )
        assert not eval_condition(
            r_direct.condition,
            {"event.rail": "NPSB", "f.out_count_10m": 0, "geo.is_home": False, "f.mins_since_sim_swap": None},
        )

        assert eval_condition(r_neither.condition, {"device.is_new": False, "geo.mismatch": False})
        assert not eval_condition(r_neither.condition, {"device.is_new": True, "geo.mismatch": False})

        assert eval_condition(
            r_any.condition,
            {"f.distinct_payees_60m": 1, "f.distinct_senders_to_payee_60m": 4, "counterparty.confirmed_fraud": False},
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
        # Code point order: 'B' (66) < 'a' (97)
        assert [r.id for r in compiled.rules] == ["R-1", "R-B", "R-a"]

    def test_compiler_cache_returns_identical_ast(self) -> None:
        clear_compiler_cache()
        text = "If f.out_count_10m >= 1, then hold it as ACCOUNT_TAKEOVER, and stop checking."
        rs1 = compile_ruleset(_make_ruleset([{"id": "R1", "priority": 1, "enabled": True, "text": text}]))
        rs2 = compile_ruleset(_make_ruleset([{"id": "R2", "priority": 2, "enabled": True, "text": text}]))
        assert rs1.rules[0].condition is rs2.rules[0].condition


# ---------------------------------------------------------------------------
# 3. Evaluator Strict JSON Typing & Semantics
# ---------------------------------------------------------------------------


class TestEvaluatorStrictTyping:
    def test_bool_is_never_int(self) -> None:
        assert eval_condition(LeafCondition("event.amount", "eq", 1), {"event.amount": True}) is False
        assert eval_condition(LeafCondition("event.amount", "eq", 0), {"event.amount": False}) is False
        assert eval_condition(LeafCondition("event.amount", "gte", 1), {"event.amount": True}) is False
        assert eval_condition(LeafCondition("event.amount", "lte", 1), {"event.amount": False}) is False
        assert eval_condition(LeafCondition("event.amount", "gt", 0), {"event.amount": True}) is False
        assert eval_condition(LeafCondition("event.amount", "lt", 2), {"event.amount": True}) is False
        assert eval_condition(LeafCondition("event.amount", "in", [1, 2]), {"event.amount": True}) is False
        assert eval_condition(LeafCondition("event.amount", "not_in", [1, 2]), {"event.amount": True}) is False
        assert eval_condition(LeafCondition("counterparty.is_new", "eq", True), {"counterparty.is_new": 1}) is False

    def test_no_coercion_between_str_int_bool(self) -> None:
        assert eval_condition(LeafCondition("event.amount", "eq", 100), {"event.amount": "100"}) is False
        assert eval_condition(LeafCondition("event.amount", "neq", 100), {"event.amount": "100"}) is False
        assert eval_condition(LeafCondition("event.rail", "eq", "NPSB"), {"event.rail": "npsb"}) is False
        assert eval_condition(LeafCondition("event.rail", "neq", "NPSB"), {"event.rail": "npsb"}) is True
        assert eval_condition(LeafCondition("event.rail", "in", ["NPSB", "RTGS"]), {"event.rail": 123}) is False
        assert eval_condition(LeafCondition("event.rail", "not_in", ["NPSB", "RTGS"]), {"event.rail": 123}) is False

    def test_missing_or_none_makes_all_ops_except_is_missing_false(self) -> None:
        for facts in ({}, {"f.mins_since_sim_swap": None}):
            assert eval_condition(LeafCondition("f.mins_since_sim_swap", "is_missing", True), facts) is True
            assert eval_condition(LeafCondition("f.mins_since_sim_swap", "is_missing", False), facts) is False
            for op, val in [
                ("eq", 10),
                ("neq", 10),
                ("gt", 0),
                ("gte", 0),
                ("lt", 100),
                ("lte", 100),
                ("in", [10, 20]),
                ("not_in", [10, 20]),
                ("contains_any", ["abc"]),
            ]:
                assert eval_condition(LeafCondition("f.mins_since_sim_swap", op, val), facts) is False  # type: ignore[arg-type]

        # Present value
        assert eval_condition(LeafCondition("f.mins_since_sim_swap", "is_missing", True), {"f.mins_since_sim_swap": 0}) is False
        assert eval_condition(LeafCondition("f.mins_since_sim_swap", "is_missing", False), {"f.mins_since_sim_swap": 0}) is True

    def test_contains_any_unicode_nfc_and_case_insensitive(self) -> None:
        # NFD decomposed "Cafe\u0301" vs NFC composed "caf\u00e9"
        nfd_haystack = "Urgent Cafe\u0301 Payment"
        nfc_needle = "caf\u00e9"
        assert eval_condition(LeafCondition("event.memo", "contains_any", [nfc_needle]), {"event.memo": nfd_haystack}) is True

        # Bangla Unicode substring
        assert eval_condition(LeafCondition("event.memo", "contains_any", ["লটারি", "জরুরি"]), {"event.memo": "আজকের জরুরি বিল"}) is True
        assert eval_condition(LeafCondition("event.memo", "contains_any", ["লটারি"]), {"event.memo": "সাধারণ ট্রান্সফার"}) is False

        # Non-string fact -> False
        assert eval_condition(LeafCondition("event.memo", "contains_any", ["123"]), {"event.memo": 123}) is False

    def test_boolean_combinator_edge_cases(self) -> None:
        assert eval_condition(AllCondition(()), {}) is True
        assert eval_condition(AnyCondition(()), {}) is False
        assert eval_condition(NotCondition(AllCondition(())), {}) is False
        assert eval_condition(NotCondition(AnyCondition(())), {}) is True


# ---------------------------------------------------------------------------
# 4. Multi-Rule Policy, Stop Flag, Disabled Rules, and Defaults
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
        # Evaluation order, deduplicated, NONE excluded
        assert reasons == ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]
        # R1 had freeze=True but was HOLD; R3 was DECLINE with freeze=False -> should_freeze MUST be False!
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
# 5. CompilationError Negative Tests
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
            # Unknown keyword
            "If f.unknown_feature_99m >= 1, then hold it as ACCOUNT_TAKEOVER, and stop here.",
            # Unsupported window in English
            "If the customer has failed to log in 2 or more times in the 99 minutes before this event, then hold it as account takeover, and stop here.",
            # Unparseable condition gibberish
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
