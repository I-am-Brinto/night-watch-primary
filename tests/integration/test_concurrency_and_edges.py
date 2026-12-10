"""Adversarial concurrency, protocol edge-case, and end-to-end banking integration tests."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from app.main import create_app

DHAKA_TZ = timezone(timedelta(hours=6))


def _ts(hour: int = 22, minute: int = 0, second: int = 0, day: int = 10) -> str:
    dt = datetime(2026, 12, day, hour, minute, second, tzinfo=DHAKA_TZ)
    return dt.isoformat()


def _ts_plus(base_hour: int, base_min: int, delta_seconds: int) -> str:
    dt = datetime(2026, 12, 10, base_hour, base_min, 0, tzinfo=DHAKA_TZ) + timedelta(
        seconds=delta_seconds
    )
    return dt.isoformat()


def _customer(customer_id: str = "C-1") -> dict[str, Any]:
    return {
        "id": customer_id,
        "segment": "SALARIED",
        "age_band": "26-35",
        "avg_monthly_out": 50000,
        "home_geo": "Dhaka",
        "account_age_days": 730,
        "last_active_days": 1,
    }


def _session_start(
    session_id: str,
    accounts: list[dict[str, Any]],
    rules: list[dict[str, Any]] | None = None,
    *,
    raw_rules_override: Any = None,
    hold_capacity_per_hour: int = 10,
    gap_timeout_ms: int = 1500,
    ts: str | None = None,
) -> dict[str, Any]:
    t = ts or _ts(22, 0, 0)
    ruleset = (
        raw_rules_override
        if raw_rules_override is not None
        else {
            "version": "R-1",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": rules or [],
        }
    )
    return {
        "session_id": session_id,
        "seq": 1,
        "ts": t,
        "received_at": t,
        "type": "SESSION_START",
        "config": {
            "night_start": _ts(22, 0, 0),
            "night_end": _ts(4, 0, 0, day=11),
            "hold_capacity_per_hour": hold_capacity_per_hour,
            "gap_timeout_ms": gap_timeout_ms,
            "accounts": accounts,
            "rules": ruleset,
        },
    }


def _transfer(
    session_id: str,
    seq: int,
    *,
    account_id: str = "A-1",
    customer_id: str = "C-1",
    amount: int = 5000,
    rail: str = "NPSB",
    counterparty_id: str = "X-100",
    counterparty_bank: str = "City Bank",
    counterparty_name: str = "Test Payee",
    first_seen: str | None = "2026-01-01",
    ts: str | None = None,
    memo: str | None = None,
) -> dict[str, Any]:
    t = ts or _ts_plus(22, 1, seq)
    payload: dict[str, Any] = {
        "session_id": session_id,
        "seq": seq,
        "ts": t,
        "received_at": t,
        "type": "TRANSFER",
        "customer": _customer(customer_id),
        "account_id": account_id,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": counterparty_id,
            "bank": counterparty_bank,
            "name": counterparty_name,
            "first_seen": first_seen,
        },
        "amount": amount,
    }
    if memo is not None:
        payload["memo"] = memo
    return payload


def _salary_credit(
    session_id: str,
    seq: int,
    *,
    account_id: str = "A-1",
    customer_id: str = "C-1",
    amount: int = 25000,
    ts: str | None = None,
) -> dict[str, Any]:
    t = ts or _ts_plus(22, 1, seq)
    return {
        "session_id": session_id,
        "seq": seq,
        "ts": t,
        "received_at": t,
        "type": "SALARY_CREDIT",
        "customer": _customer(customer_id),
        "account_id": account_id,
        "amount": amount,
        "source": "ACME Corp Payroll",
    }


def _analyst_verdict(
    session_id: str,
    seq: int,
    *,
    ref_seq: int,
    verdict: str,
    ts: str | None = None,
) -> dict[str, Any]:
    t = ts or _ts_plus(22, 5, seq)
    return {
        "session_id": session_id,
        "seq": seq,
        "ts": t,
        "received_at": t,
        "type": "ANALYST_VERDICT",
        "ref_seq": ref_seq,
        "verdict": verdict,
    }


def _rules_update(
    session_id: str,
    seq: int,
    rules_payload: dict[str, Any],
    *,
    ts: str | None = None,
) -> dict[str, Any]:
    t = ts or _ts_plus(22, 2, seq)
    return {
        "session_id": session_id,
        "seq": seq,
        "ts": t,
        "received_at": t,
        "type": "RULES_UPDATE",
        "rules": rules_payload,
    }


def _make_client() -> httpx.AsyncClient:
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=10.0)


# ---------------------------------------------------------------------------
# 1. Simultaneous rush-hour withdrawals (no overspending)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_simultaneous_rush_hour_withdrawals_no_overspending() -> None:
    """30 concurrent 5,000 Taka withdrawals against 50,000 opening balance:
    EXACTLY 10 APPROVE (total 50,000, final balance 0), EXACTLY 20 DECLINE
    (INSUFFICIENT_FUNDS), zero negative balances, well under 8 seconds.
    """
    async with _make_client() as client:
        start_resp = await client.post(
            "/decide",
            json=_session_start(
                "S-RUSH",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
            ),
        )
        assert start_resp.status_code == 200
        assert start_resp.json()["decision"] == "ACK"

        t0 = time.perf_counter()
        # Submit seqs 2..31 concurrently (even reversed/interleaved arrival order).
        seqs = list(range(2, 32))
        tasks = [
            asyncio.create_task(
                client.post(
                    "/decide",
                    json=_transfer("S-RUSH", seq, amount=5000),
                )
            )
            for seq in reversed(seqs)
        ]
        responses = await asyncio.gather(*tasks)
        elapsed = time.perf_counter() - t0

        assert elapsed < 8.0, f"Rush-hour withdrawals took too long: {elapsed:.2f}s"

        by_seq: dict[int, dict[str, Any]] = {}
        for seq, resp in zip(reversed(seqs), responses):
            assert resp.status_code == 200
            body = resp.json()
            assert body["balance_after"] >= 0, f"Negative balance on seq={seq}: {body}"
            by_seq[seq] = body

        approves = [seq for seq, b in by_seq.items() if b["decision"] == "APPROVE"]
        declines = [seq for seq, b in by_seq.items() if b["decision"] == "DECLINE"]

        assert len(approves) == 10
        assert len(declines) == 20
        assert sorted(approves) == list(range(2, 12))
        assert sorted(declines) == list(range(12, 32))

        # Verify exact balance progression down to 0 and stayed at 0.
        for i, seq in enumerate(range(2, 12), start=1):
            assert by_seq[seq]["balance_after"] == 50000 - i * 5000
            assert by_seq[seq]["reason_codes"] == ["NONE"]

        for seq in range(12, 32):
            assert by_seq[seq]["balance_after"] == 0
            assert by_seq[seq]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
            assert by_seq[seq]["matched_rules"] == []
            assert by_seq[seq]["actions"] == []

        assert by_seq[31]["balance_after"] == 0


# ---------------------------------------------------------------------------
# 2. Multi-session isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_session_isolation() -> None:
    """5 concurrent independent sessions (S-ISO-1..S-ISO-5) sharing the same
    account_id/customer_id/payee names must have zero cross-session leakage
    for balances, rules, freezes, and confirmed fraud payees.
    """
    async with _make_client() as client:
        # S-ISO-1: freezes A-1 on any transfer >= 10000, also marks X-SHARED as confirmed fraud.
        # S-ISO-2: same A-1 and X-SHARED, rule checks counterparty.confirmed_fraud -> should NOT fire.
        # S-ISO-3: holds any transfer >= 5000, balance 20000.
        # S-ISO-4: declines transfers >= 30000 without freeze, balance 100000.
        # S-ISO-5: no rules, balance 12000, approves 10000 then declines 5000 for insufficient funds.
        starts = [
            _session_start(
                "S-ISO-1",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
                rules=[
                    {
                        "id": "R-FREEZE-1",
                        "priority": 10,
                        "enabled": True,
                        "text": "If event.amount >= 10000, then decline it as ACCOUNT_TAKEOVER, freeze the account, and stop here.",
                    }
                ],
            ),
            _session_start(
                "S-ISO-2",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 60000}],
                rules=[
                    {
                        "id": "R-CF-2",
                        "priority": 10,
                        "enabled": True,
                        "text": "If counterparty.confirmed_fraud == true, then decline it as SOCIAL_ENGINEERING_SCAM, and stop here.",
                    }
                ],
            ),
            _session_start(
                "S-ISO-3",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 20000}],
                rules=[
                    {
                        "id": "R-HOLD-3",
                        "priority": 10,
                        "enabled": True,
                        "text": "If event.amount >= 5000, then hold it as MULE_ACTIVITY, and stop here.",
                    }
                ],
            ),
            _session_start(
                "S-ISO-4",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
                rules=[
                    {
                        "id": "R-DEC-4",
                        "priority": 10,
                        "enabled": True,
                        "text": "If event.amount >= 30000, then decline it as CARD_TESTING, and stop here.",
                    }
                ],
            ),
            _session_start(
                "S-ISO-5",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 12000}],
                rules=[],
            ),
        ]

        start_resps = await asyncio.gather(
            *(client.post("/decide", json=s) for s in starts)
        )
        for r in start_resps:
            assert r.status_code == 200
            assert r.json()["decision"] == "ACK"

        async def run_iso_1() -> dict[str, Any]:
            # seq 2: transfer 15000 -> DECLINE + FREEZE
            r2 = await client.post(
                "/decide",
                json=_transfer("S-ISO-1", 2, amount=15000, counterparty_id="X-SHARED"),
            )
            # seq 3: analyst marks seq 2 as FRAUD -> X-SHARED is confirmed fraud in S-ISO-1 only
            r3 = await client.post(
                "/decide",
                json=_analyst_verdict("S-ISO-1", 3, ref_seq=2, verdict="FRAUD"),
            )
            # seq 4: small transfer -> ACCOUNT_FROZEN
            r4 = await client.post(
                "/decide",
                json=_transfer("S-ISO-1", 4, amount=100, counterparty_id="X-SHARED"),
            )
            return {"r2": r2.json(), "r3": r3.json(), "r4": r4.json()}

        async def run_iso_2() -> dict[str, Any]:
            await asyncio.sleep(0.01)
            # seq 2: transfer 15000 to X-SHARED -> must NOT be frozen and confirmed_fraud must be False!
            r2 = await client.post(
                "/decide",
                json=_transfer("S-ISO-2", 2, amount=15000, counterparty_id="X-SHARED"),
            )
            return {"r2": r2.json()}

        async def run_iso_3() -> dict[str, Any]:
            r2 = await client.post(
                "/decide",
                json=_transfer("S-ISO-3", 2, amount=7000, counterparty_id="X-SHARED"),
            )
            return {"r2": r2.json()}

        async def run_iso_4() -> dict[str, Any]:
            r2 = await client.post(
                "/decide",
                json=_transfer("S-ISO-4", 2, amount=35000, counterparty_id="X-SHARED"),
            )
            r3 = await client.post(
                "/decide",
                json=_transfer("S-ISO-4", 3, amount=20000, counterparty_id="X-SHARED"),
            )
            return {"r2": r2.json(), "r3": r3.json()}

        async def run_iso_5() -> dict[str, Any]:
            r2 = await client.post(
                "/decide",
                json=_transfer("S-ISO-5", 2, amount=10000, counterparty_id="X-SHARED"),
            )
            r3 = await client.post(
                "/decide",
                json=_transfer("S-ISO-5", 3, amount=5000, counterparty_id="X-SHARED"),
            )
            return {"r2": r2.json(), "r3": r3.json()}

        res1, res2, res3, res4, res5 = await asyncio.gather(
            run_iso_1(), run_iso_2(), run_iso_3(), run_iso_4(), run_iso_5()
        )

        # Verify S-ISO-1
        assert res1["r2"]["decision"] == "DECLINE"
        assert res1["r2"]["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert res1["r2"]["balance_after"] == 50000
        assert res1["r3"]["decision"] == "ACK"
        assert res1["r4"]["decision"] == "DECLINE"
        assert res1["r4"]["reason_codes"] == ["ACCOUNT_FROZEN"]

        # Verify S-ISO-2 (zero leakage of freeze or confirmed_fraud from S-ISO-1)
        assert res2["r2"]["decision"] == "APPROVE"
        assert res2["r2"]["balance_after"] == 45000
        assert res2["r2"]["facts"] == {"counterparty.confirmed_fraud": False}

        # Verify S-ISO-3
        assert res3["r2"]["decision"] == "HOLD"
        assert res3["r2"]["matched_rules"] == ["R-HOLD-3"]
        assert res3["r2"]["balance_after"] == 13000

        # Verify S-ISO-4 (declined 35000 without freeze, then approved 20000)
        assert res4["r2"]["decision"] == "DECLINE"
        assert res4["r2"]["reason_codes"] == ["CARD_TESTING"]
        assert res4["r2"]["actions"] == []
        assert res4["r2"]["balance_after"] == 100000
        assert res4["r3"]["decision"] == "APPROVE"
        assert res4["r3"]["balance_after"] == 80000

        # Verify S-ISO-5
        assert res5["r2"]["decision"] == "APPROVE"
        assert res5["r2"]["balance_after"] == 2000
        assert res5["r3"]["decision"] == "DECLINE"
        assert res5["r3"]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        assert res5["r3"]["balance_after"] == 2000


# ---------------------------------------------------------------------------
# 3. Gap timeout & stale seq over HTTP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gap_timeout_and_stale_seq_over_http() -> None:
    """With gap_timeout_ms=100: send seq 1, then seq 3 (skipping seq 2).
    Seq 3 completes after ~100ms; late seq 2 returns 409 STALE_SEQ.
    """
    async with _make_client() as client:
        r1 = await client.post(
            "/decide",
            json=_session_start(
                "S-GAP",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
                gap_timeout_ms=100,
            ),
        )
        assert r1.status_code == 200

        t0 = time.perf_counter()
        r3 = await client.post("/decide", json=_transfer("S-GAP", 3, amount=4000))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert r3.status_code == 200
        assert r3.json()["decision"] == "APPROVE"
        assert r3.json()["balance_after"] == 46000
        assert elapsed_ms >= 80.0, f"Expected gap timeout ~100ms, got {elapsed_ms:.1f}ms"
        assert elapsed_ms < 2000.0, f"Gap timeout took unexpectedly long: {elapsed_ms:.1f}ms"

        # Late seq 2 must return 409 STALE_SEQ
        r2_late = await client.post("/decide", json=_transfer("S-GAP", 2, amount=1000))
        assert r2_late.status_code == 409
        assert r2_late.json() == {"error": "STALE_SEQ"}


# ---------------------------------------------------------------------------
# 4. Invalid 400 does not consume seq
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_400_does_not_consume_seq() -> None:
    """Send seq 1, then invalid seq 2 (MISSING_FIELD and UNKNOWN_ACCOUNT),
    then valid seq 2. Valid seq 2 must succeed cleanly.
    """
    async with _make_client() as client:
        r1 = await client.post(
            "/decide",
            json=_session_start(
                "S-INV400",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 20000}],
            ),
        )
        assert r1.status_code == 200

        # Invalid seq 2 #1: MISSING_FIELD (missing amount)
        missing_amount = _transfer("S-INV400", 2, amount=1000)
        del missing_amount["amount"]
        r_bad1 = await client.post("/decide", json=missing_amount)
        assert r_bad1.status_code == 400
        assert r_bad1.json() == {"error": "MISSING_FIELD"}

        # Invalid seq 2 #2: UNKNOWN_ACCOUNT
        r_bad2 = await client.post(
            "/decide",
            json=_transfer("S-INV400", 2, account_id="A-NO-SUCH", amount=1000),
        )
        assert r_bad2.status_code == 400
        assert r_bad2.json() == {"error": "UNKNOWN_ACCOUNT"}

        # Valid seq 2 must still be accepted cleanly as next_expected_seq == 2
        r_ok = await client.post(
            "/decide",
            json=_transfer("S-INV400", 2, account_id="A-1", amount=3000),
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["decision"] == "APPROVE"
        assert body["balance_after"] == 17000


# ---------------------------------------------------------------------------
# 5. 422 COMPILATION_FAILED on SESSION_START
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compilation_failed_on_session_start_keeps_session_and_falls_back() -> None:
    """Unparseable initial ruleset returns 422 COMPILATION_FAILED, consumes seq 1,
    keeps session/accounts created, and seq 2 money event falls back to default APPROVE.
    """
    bad_rules = {
        "version": "R-BAD-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-BROKEN",
                "priority": 10,
                "enabled": True,
                "text": "If the moon is made of cheese, then decline it as account takeover, and stop here.",
            }
        ],
    }

    async with _make_client() as client:
        start_event = _session_start(
            "S-BAD-START",
            accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 40000}],
            raw_rules_override=bad_rules,
        )
        r1 = await client.post("/decide", json=start_event)
        assert r1.status_code == 422
        assert r1.json() == {"error": "COMPILATION_FAILED"}

        # Seq 1 was consumed and cached: replaying exact seq 1 returns cached 422.
        r1_dup = await client.post("/decide", json=start_event)
        assert r1_dup.status_code == 422
        assert r1_dup.json() == {"error": "COMPILATION_FAILED"}

        # Seq 2 money event succeeds immediately (session & account exist) and falls back to APPROVE.
        r2 = await client.post(
            "/decide",
            json=_transfer("S-BAD-START", 2, account_id="A-1", amount=12000),
        )
        assert r2.status_code == 200
        body = r2.json()
        assert body["decision"] == "APPROVE"
        assert body["reason_codes"] == ["NONE"]
        assert body["matched_rules"] == []
        assert body["actions"] == []
        assert body["balance_after"] == 28000


# ---------------------------------------------------------------------------
# 6. 422 COMPILATION_FAILED on RULES_UPDATE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compilation_failed_on_rules_update_retains_previous_ruleset() -> None:
    """Unparseable RULES_UPDATE returns 422 COMPILATION_FAILED, consumes its seq,
    and retains the PREVIOUS active ruleset for subsequent events.
    """
    async with _make_client() as client:
        r1 = await client.post(
            "/decide",
            json=_session_start(
                "S-BAD-UPD",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
                rules=[
                    {
                        "id": "R-ORIG",
                        "priority": 10,
                        "enabled": True,
                        "text": "If event.amount >= 10000, then hold it as SOCIAL_ENGINEERING_SCAM, and stop here.",
                    }
                ],
            ),
        )
        assert r1.status_code == 200

        # Seq 2: invalid RULES_UPDATE -> 422 COMPILATION_FAILED
        bad_update = _rules_update(
            "S-BAD-UPD",
            2,
            {
                "version": "R-2-BAD",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-UNPARSEABLE",
                        "priority": 5,
                        "enabled": True,
                        "text": "Completely garbled unparseable text with no valid condition, decision, or stop directive.",
                    }
                ],
            },
        )
        r2 = await client.post("/decide", json=bad_update)
        assert r2.status_code == 422
        assert r2.json() == {"error": "COMPILATION_FAILED"}

        # Seq 3: transfer >= 10000 must still trigger R-ORIG from seq 1!
        r3 = await client.post(
            "/decide",
            json=_transfer("S-BAD-UPD", 3, account_id="A-1", amount=15000),
        )
        assert r3.status_code == 200
        body = r3.json()
        assert body["decision"] == "HOLD"
        assert body["matched_rules"] == ["R-ORIG"]
        assert body["reason_codes"] == ["SOCIAL_ENGINEERING_SCAM"]
        assert body["balance_after"] == 35000


# ---------------------------------------------------------------------------
# 7. Full end-to-end INTERNAL transfer + HOLD + ANALYST_VERDICT + confirmed_fraud
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_internal_transfer_hold_analyst_verdict_and_confirmed_fraud() -> None:
    """End-to-end INTERNAL transfer hold -> LEGIT credits receiver;
    second held transfer to X-999 -> FRAUD releases sender funds AND teaches
    counterparty.confirmed_fraud == True for subsequent transfers to X-999.
    """
    rules = [
        {
            "id": "R-CONFIRMED-FRAUD",
            "priority": 5,
            "enabled": True,
            "text": "If counterparty.confirmed_fraud == true, then decline it as SOCIAL_ENGINEERING_SCAM, and stop here.",
        },
        {
            "id": "R-HOLD-LARGE",
            "priority": 10,
            "enabled": True,
            "text": "If event.amount >= 20000, then hold it as MULE_ACTIVITY, and stop here.",
        },
    ]

    async with _make_client() as client:
        r1 = await client.post(
            "/decide",
            json=_session_start(
                "S-INTERNAL",
                accounts=[
                    {"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                    {"account_id": "A-2", "customer_id": "C-2", "balance": 10000},
                ],
                rules=rules,
            ),
        )
        assert r1.status_code == 200

        # Seq 2: A-1 transfers 20,000 INTERNAL to A-2 -> HOLD by R-HOLD-LARGE
        r2 = await client.post(
            "/decide",
            json=_transfer(
                "S-INTERNAL",
                2,
                account_id="A-1",
                customer_id="C-1",
                amount=20000,
                rail="INTERNAL",
                counterparty_id="A-2",
                counterparty_bank="Byte Bank",
                counterparty_name="Bob",
            ),
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["decision"] == "HOLD"
        assert b2["matched_rules"] == ["R-HOLD-LARGE"]
        assert b2["balance_after"] == 80000

        # Seq 3: A-2 tries to spend 15,000 BEFORE verdict -> INSUFFICIENT_FUNDS (still 10,000)
        r3 = await client.post(
            "/decide",
            json=_transfer(
                "S-INTERNAL",
                3,
                account_id="A-2",
                customer_id="C-2",
                amount=15000,
                rail="NPSB",
                counterparty_id="X-SHOP",
            ),
        )
        assert r3.status_code == 200
        b3 = r3.json()
        assert b3["decision"] == "DECLINE"
        assert b3["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        assert b3["balance_after"] == 10000

        # Seq 4: Analyst sends LEGIT for seq 2 -> A-2 credited +20,000 (now 30,000)
        r4 = await client.post(
            "/decide",
            json=_analyst_verdict("S-INTERNAL", 4, ref_seq=2, verdict="LEGIT"),
        )
        assert r4.status_code == 200
        assert r4.json()["decision"] == "ACK"

        # Seq 5: A-2 now spends 15,000 -> APPROVE, balance_after == 15,000
        r5 = await client.post(
            "/decide",
            json=_transfer(
                "S-INTERNAL",
                5,
                account_id="A-2",
                customer_id="C-2",
                amount=15000,
                rail="NPSB",
                counterparty_id="X-SHOP",
            ),
        )
        assert r5.status_code == 200
        b5 = r5.json()
        assert b5["decision"] == "APPROVE"
        assert b5["balance_after"] == 15000

        # Seq 6: Second held transfer from A-1 to X-999 (25,000) -> HOLD, A-1 balance_after == 55,000
        r6 = await client.post(
            "/decide",
            json=_transfer(
                "S-INTERNAL",
                6,
                account_id="A-1",
                customer_id="C-1",
                amount=25000,
                rail="NPSB",
                counterparty_id="X-999",
            ),
        )
        assert r6.status_code == 200
        b6 = r6.json()
        assert b6["decision"] == "HOLD"
        assert b6["matched_rules"] == ["R-HOLD-LARGE"]
        assert b6["balance_after"] == 55000

        # Seq 7: Analyst sends FRAUD for seq 6 -> funds released back to A-1 (80,000) AND X-999 learned
        r7 = await client.post(
            "/decide",
            json=_analyst_verdict("S-INTERNAL", 7, ref_seq=6, verdict="FRAUD"),
        )
        assert r7.status_code == 200
        assert r7.json()["decision"] == "ACK"

        # Seq 8: Subsequent transfer from A-1 to X-999 (1,000) sees counterparty.confirmed_fraud == True
        # AND confirms A-1 balance was released back to 80,000!
        r8 = await client.post(
            "/decide",
            json=_transfer(
                "S-INTERNAL",
                8,
                account_id="A-1",
                customer_id="C-1",
                amount=1000,
                rail="NPSB",
                counterparty_id="X-999",
            ),
        )
        assert r8.status_code == 200
        b8 = r8.json()
        assert b8["decision"] == "DECLINE"
        assert b8["reason_codes"] == ["SOCIAL_ENGINEERING_SCAM"]
        assert b8["matched_rules"] == ["R-CONFIRMED-FRAUD"]
        assert b8["facts"]["counterparty.confirmed_fraud"] is True
        assert b8["balance_after"] == 80000


# ---------------------------------------------------------------------------
# 8. Hold capacity per Dhaka hour & non-refill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hold_capacity_per_dhaka_hour_and_non_refill() -> None:
    """hold_capacity_per_hour = 1:
    - 1st HOLD uses the slot in 22:00 Dhaka hour.
    - Analyst resolves it as FRAUD -> slot does NOT refill.
    - 2nd HOLD in same Dhaka hour -> APPROVE with ["HOLD_CAPACITY_EXCEEDED"] and matched_rules preserved.
    - 3rd HOLD in NEXT Dhaka hour (+1h) -> succeeds as HOLD.
    """
    rules = [
        {
            "id": "R-HOLD-ALL",
            "priority": 10,
            "enabled": True,
            "text": "If event.amount >= 5000, then hold it as ACCOUNT_TAKEOVER, and stop here.",
        }
    ]

    async with _make_client() as client:
        r1 = await client.post(
            "/decide",
            json=_session_start(
                "S-CAP",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
                rules=rules,
                hold_capacity_per_hour=1,
            ),
        )
        assert r1.status_code == 200

        # Seq 2: First HOLD at 22:10+06:00 -> uses the 1 slot for hour 22
        r2 = await client.post(
            "/decide",
            json=_transfer("S-CAP", 2, amount=10000, ts=_ts(22, 10, 0)),
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["decision"] == "HOLD"
        assert b2["reason_codes"] == ["ACCOUNT_TAKEOVER"]
        assert b2["matched_rules"] == ["R-HOLD-ALL"]
        assert b2["balance_after"] == 90000

        # Seq 3: Analyst resolves seq 2 as FRAUD -> funds released to 100,000, slot does NOT refill
        r3 = await client.post(
            "/decide",
            json=_analyst_verdict("S-CAP", 3, ref_seq=2, verdict="FRAUD", ts=_ts(22, 20, 0)),
        )
        assert r3.status_code == 200
        assert r3.json()["decision"] == "ACK"

        # Seq 4: Second HOLD in SAME Dhaka hour (22:55+06:00) -> downgraded to APPROVE (HOLD_CAPACITY_EXCEEDED)
        r4 = await client.post(
            "/decide",
            json=_transfer("S-CAP", 4, amount=10000, ts=_ts(22, 55, 0)),
        )
        assert r4.status_code == 200
        b4 = r4.json()
        assert b4["decision"] == "APPROVE"
        assert b4["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert b4["matched_rules"] == ["R-HOLD-ALL"]
        assert b4["balance_after"] == 90000

        # Seq 5: Third HOLD in NEXT Dhaka hour (23:01+06:00) -> succeeds as HOLD
        r5 = await client.post(
            "/decide",
            json=_transfer("S-CAP", 5, amount=10000, ts=_ts(23, 1, 0)),
        )
        assert r5.status_code == 200
        b5 = r5.json()
        assert b5["decision"] == "HOLD"
        assert b5["reason_codes"] == ["ACCOUNT_TAKEOVER"]
        assert b5["matched_rules"] == ["R-HOLD-ALL"]
        assert b5["balance_after"] == 80000


# ---------------------------------------------------------------------------
# 9. Freeze permanence + money-in into frozen account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_freeze_permanence_and_money_in_into_frozen_account() -> None:
    """Rule declines with freeze -> actions=[{type: FREEZE, account_id: A-1}];
    subsequent SALARY_CREDIT still APPROVEs and credits balance;
    subsequent TRANSFER is DECLINEd with ["ACCOUNT_FROZEN"].
    """
    rules = [
        {
            "id": "R-FREEZE",
            "priority": 10,
            "enabled": True,
            "text": "If event.amount >= 50000, then decline it as ACCOUNT_TAKEOVER, freeze the account, and stop here.",
        }
    ]

    async with _make_client() as client:
        r1 = await client.post(
            "/decide",
            json=_session_start(
                "S-FREEZE",
                accounts=[{"account_id": "A-1", "customer_id": "C-1", "balance": 60000}],
                rules=rules,
            ),
        )
        assert r1.status_code == 200

        # Seq 2: Triggers decline + freeze
        r2 = await client.post(
            "/decide",
            json=_transfer("S-FREEZE", 2, amount=50000),
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["decision"] == "DECLINE"
        assert b2["reason_codes"] == ["ACCOUNT_TAKEOVER"]
        assert b2["matched_rules"] == ["R-FREEZE"]
        assert b2["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert b2["balance_after"] == 60000

        # Seq 3: SALARY_CREDIT into frozen account still APPROVEs and credits balance
        r3 = await client.post(
            "/decide",
            json=_salary_credit("S-FREEZE", 3, account_id="A-1", amount=25000),
        )
        assert r3.status_code == 200
        b3 = r3.json()
        assert b3["decision"] == "APPROVE"
        assert b3["reason_codes"] == ["NONE"]
        assert b3["matched_rules"] == []
        assert b3["actions"] == []
        assert b3["balance_after"] == 85000

        # Seq 4: Subsequent small TRANSFER is DECLINEd with ACCOUNT_FROZEN (freeze is permanent)
        r4 = await client.post(
            "/decide",
            json=_transfer("S-FREEZE", 4, amount=1000),
        )
        assert r4.status_code == 200
        b4 = r4.json()
        assert b4["decision"] == "DECLINE"
        assert b4["reason_codes"] == ["ACCOUNT_FROZEN"]
        assert b4["matched_rules"] == []
        assert b4["actions"] == []
        assert b4["balance_after"] == 85000
