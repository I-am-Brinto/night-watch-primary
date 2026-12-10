"""Unit tests for SessionManager, idempotency, and EventSequencer."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.core.event_sequencer import EventSequencer
from app.core.session_manager import SessionManager
from app.state.models import (
    CanonicalEvent,
    CompilationError,
    ConflictError,
    EventType,
    SessionState,
    ValidationError,
)

DHAKA_TZ = timezone(timedelta(hours=6))


def _make_event(
    *,
    session_id: str = "S-1",
    seq: int = 1,
    event_type: EventType = EventType.LOGIN,
    extra: dict[str, Any] | None = None,
    ts_offset_seconds: int = 0,
) -> CanonicalEvent:
    base_ts = datetime(2026, 12, 10, 22, 30, 0, tzinfo=DHAKA_TZ) + timedelta(
        seconds=ts_offset_seconds or seq * 10
    )
    ts_raw = base_ts.isoformat()
    payload: dict[str, Any] = {
        "session_id": session_id,
        "seq": seq,
        "type": event_type.value,
        "ts": ts_raw,
        "received_at": ts_raw,
    }
    if extra:
        payload.update(extra)
    canonical_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return CanonicalEvent(
        session_id=session_id,
        seq=seq,
        type=event_type,
        ts=base_ts,
        ts_raw=ts_raw,
        received_at=base_ts,
        received_at_raw=ts_raw,
        raw_payload=payload,
        canonical_payload_json=canonical_json,
    )


def _make_session_start(
    *,
    session_id: str = "S-1",
    seq: int = 1,
    gap_timeout_ms: int | None = 80,
    accounts: list[dict[str, Any]] | None = None,
    default_rule: dict[str, Any] | None = None,
) -> CanonicalEvent:
    config: dict[str, Any] = {
        "night_start": "2026-12-10T22:30:00+06:00",
        "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": 5,
        "accounts": accounts
        if accounts is not None
        else [
            {"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
            {"account_id": "A-2", "customer_id": "C-2", "balance": 50000},
        ],
        "rules": {
            "version": "R-1",
            "default": default_rule or {"decision": "APPROVE", "reason": "NONE"},
            "rules": [],
        },
    }
    if gap_timeout_ms is not None:
        config["gap_timeout_ms"] = gap_timeout_ms
    return _make_event(
        session_id=session_id,
        seq=seq,
        event_type=EventType.SESSION_START,
        extra={"config": config},
    )


def _make_transfer(
    *,
    session_id: str = "S-1",
    seq: int,
    account_id: str = "A-1",
    amount: int = 1000,
    rail: str = "NPSB",
    counterparty_account_id: str = "EXT-9",
) -> CanonicalEvent:
    return _make_event(
        session_id=session_id,
        seq=seq,
        event_type=EventType.TRANSFER,
        extra={
            "account_id": account_id,
            "amount": amount,
            "rail": rail,
            "counterparty": {
                "account_id": counterparty_account_id,
                "first_seen": None,
            },
        },
    )


def _recording_processor(log: list[tuple[str, int]]):
    def _proc(event: CanonicalEvent, session: SessionState) -> tuple[int, dict[str, Any]]:
        log.append((event.session_id, event.seq))
        return (
            200,
            {
                "decision": "ACK" if not event.is_money_event else "APPROVE",
                "seq": event.seq,
                "order_index": len(log),
            },
        )

    return _proc


@pytest.mark.asyncio
async def test_in_order_processing_and_session_creation():
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    s1 = await seq_engine.submit_event(
        _make_session_start(
            default_rule={"decision": "HOLD", "reason": "DORMANT_REACTIVATION"}
        )
    )
    assert s1[0] == 200
    session = sm.get_session("S-1")
    assert session is not None
    assert session.default_decision == "HOLD"
    assert session.default_reason == "DORMANT_REACTIVATION"
    assert session.accounts["A-1"].available_balance == 100000
    assert session.customer_to_account["C-1"] == "A-1"
    assert session.next_expected_seq == 2

    s2 = await seq_engine.submit_event(_make_event(seq=2, event_type=EventType.LOGIN))
    s3 = await seq_engine.submit_event(_make_transfer(seq=3, account_id="A-1"))

    assert s2[1]["seq"] == 2
    assert s3[1]["seq"] == 3
    assert log == [("S-1", 1), ("S-1", 2), ("S-1", 3)]
    assert session.next_expected_seq == 4


@pytest.mark.asyncio
async def test_out_of_order_wave_4_then_3():
    """Night 0 wave pattern: seq=4 arrives before seq=3; must execute 3 then 4."""
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    await seq_engine.submit_event(_make_session_start(gap_timeout_ms=200))
    await seq_engine.submit_event(_make_event(seq=2, event_type=EventType.LOGIN))

    task4 = asyncio.create_task(
        seq_engine.submit_event(_make_transfer(seq=4, account_id="A-1"))
    )
    await asyncio.sleep(0.02)
    assert log == [("S-1", 1), ("S-1", 2)]

    res3 = await seq_engine.submit_event(_make_event(seq=3, event_type=EventType.SIM_SWAP))
    res4 = await task4

    assert log == [("S-1", 1), ("S-1", 2), ("S-1", 3), ("S-1", 4)]
    assert res3[1]["order_index"] == 3
    assert res4[1]["order_index"] == 4
    session = sm.get_session("S-1")
    assert session is not None
    assert session.pending_events == {}
    assert session.gap_timer_handle is None


@pytest.mark.asyncio
async def test_gap_timeout_skips_missing_seq_and_late_arrival_is_stale():
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    await seq_engine.submit_event(_make_session_start(gap_timeout_ms=80))
    await seq_engine.submit_event(_make_event(seq=2, event_type=EventType.LOGIN))

    # seq=3 is missing; seq=4 arrives and waits ~80ms, then skips 3 and executes 4.
    t0 = time.monotonic()
    res4 = await seq_engine.submit_event(_make_transfer(seq=4, account_id="A-1"))
    elapsed = time.monotonic() - t0

    assert res4[0] == 200
    assert elapsed >= 0.06
    assert log == [("S-1", 1), ("S-1", 2), ("S-1", 4)]

    session = sm.get_session("S-1")
    assert session is not None
    assert 3 in session.skipped_seqs
    assert session.next_expected_seq == 5

    # Late arrival of seq=3 must return 409 STALE_SEQ.
    with pytest.raises(ConflictError) as exc_info:
        await seq_engine.submit_event(_make_event(seq=3, event_type=EventType.SIM_SWAP))
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "STALE_SEQ"


@pytest.mark.asyncio
async def test_multi_seq_contiguous_gap_resolves_in_single_timeout():
    """When seq 2 & 3 are both missing and seq 4 arrives, skip 2 & 3 in one timeout."""
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    await seq_engine.submit_event(_make_session_start(gap_timeout_ms=80))

    t0 = time.monotonic()
    res4 = await seq_engine.submit_event(_make_event(seq=4, event_type=EventType.LOGIN))
    elapsed = time.monotonic() - t0

    assert res4[0] == 200
    assert elapsed < 0.25  # Single timeout (~80ms), not 2x
    assert log == [("S-1", 1), ("S-1", 4)]

    session = sm.get_session("S-1")
    assert session is not None
    assert session.skipped_seqs == {2, 3}
    assert session.next_expected_seq == 5

    for stale_seq in (2, 3):
        with pytest.raises(ConflictError) as exc_info:
            await seq_engine.submit_event(_make_event(seq=stale_seq))
        assert exc_info.value.code == "STALE_SEQ"


@pytest.mark.asyncio
async def test_multiple_separate_gaps():
    """seq 2 missing, seq 3 arrives, seq 4 missing, seq 5 arrives -> two gap timers."""
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    await seq_engine.submit_event(_make_session_start(gap_timeout_ms=80))

    task3 = asyncio.create_task(seq_engine.submit_event(_make_event(seq=3)))
    await asyncio.sleep(0.02)
    # Submitting seq 5 must NOT reset the timer already running for seq 2.
    task5 = asyncio.create_task(seq_engine.submit_event(_make_event(seq=5)))

    res3, res5 = await asyncio.gather(task3, task5)
    assert res3[0] == 200
    assert res5[0] == 200
    assert log == [("S-1", 1), ("S-1", 3), ("S-1", 5)]

    session = sm.get_session("S-1")
    assert session is not None
    assert session.skipped_seqs == {2, 4}
    assert session.next_expected_seq == 6


@pytest.mark.asyncio
async def test_duplicate_processed_event_returns_exact_cached_response():
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    start_evt = _make_session_start(gap_timeout_ms=80)
    r1 = await seq_engine.submit_event(start_evt)
    r1_dup = await seq_engine.submit_event(start_evt)
    assert r1 == r1_dup

    evt2 = _make_transfer(seq=2, account_id="A-1", amount=5000)
    r2 = await seq_engine.submit_event(evt2)
    r2_dup = await seq_engine.submit_event(evt2)
    assert r2 == r2_dup
    assert log == [("S-1", 1), ("S-1", 2)]  # Processor invoked only once per seq


@pytest.mark.asyncio
async def test_duplicate_pending_event_coalesces_and_processes_once():
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    await seq_engine.submit_event(_make_session_start(gap_timeout_ms=200))

    evt3 = _make_transfer(seq=3, account_id="A-1", amount=2500)
    t_first = asyncio.create_task(seq_engine.submit_event(evt3))
    await asyncio.sleep(0.015)
    t_second = asyncio.create_task(seq_engine.submit_event(evt3))
    await asyncio.sleep(0.015)

    # Now supply seq=2 to release seq=3.
    await seq_engine.submit_event(_make_event(seq=2))
    res_first, res_second = await asyncio.gather(t_first, t_second)

    assert res_first == res_second
    assert log == [("S-1", 1), ("S-1", 2), ("S-1", 3)]


@pytest.mark.asyncio
async def test_payload_mismatch_for_processed_and_pending():
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    await seq_engine.submit_event(_make_session_start(gap_timeout_ms=200))
    await seq_engine.submit_event(_make_transfer(seq=2, account_id="A-1", amount=1000))

    # Processed payload mismatch
    with pytest.raises(ConflictError) as exc_processed:
        await seq_engine.submit_event(_make_transfer(seq=2, account_id="A-1", amount=9999))
    assert exc_processed.value.status_code == 409
    assert exc_processed.value.code == "PAYLOAD_MISMATCH"

    # Pending payload mismatch
    t4 = asyncio.create_task(
        seq_engine.submit_event(_make_transfer(seq=4, account_id="A-1", amount=1000))
    )
    await asyncio.sleep(0.015)

    with pytest.raises(ConflictError) as exc_pending:
        await seq_engine.submit_event(_make_transfer(seq=4, account_id="A-1", amount=2000))
    assert exc_pending.value.status_code == 409
    assert exc_pending.value.code == "PAYLOAD_MISMATCH"

    # Unblock seq=4 cleanly
    await seq_engine.submit_event(_make_event(seq=3))
    res4 = await t4
    assert res4[0] == 200


@pytest.mark.asyncio
async def test_400_unknown_session_and_unknown_account_do_not_consume_seq():
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    # UNKNOWN_SESSION before SESSION_START
    with pytest.raises(ValidationError) as exc_sess:
        await seq_engine.submit_event(_make_event(session_id="S-NOPE", seq=2))
    assert exc_sess.value.status_code == 400
    assert exc_sess.value.code == "UNKNOWN_SESSION"
    assert sm.get_session("S-NOPE") is None

    # SESSION_START with seq != 1 -> 400, does not create session
    with pytest.raises(ValidationError) as exc_start_seq:
        await seq_engine.submit_event(_make_session_start(session_id="S-BAD", seq=2))
    assert exc_start_seq.value.status_code == 400
    assert exc_start_seq.value.code == "INVALID_FIELD"
    assert sm.get_session("S-BAD") is None

    await seq_engine.submit_event(_make_session_start(session_id="S-1", gap_timeout_ms=80))
    session = sm.get_session("S-1")
    assert session is not None
    assert session.next_expected_seq == 2

    # In-order UNKNOWN_ACCOUNT must NOT consume seq=2
    with pytest.raises(ValidationError) as exc_acc:
        await seq_engine.submit_event(
            _make_transfer(session_id="S-1", seq=2, account_id="A-UNKNOWN")
        )
    assert exc_acc.value.status_code == 400
    assert exc_acc.value.code == "UNKNOWN_ACCOUNT"
    assert session.next_expected_seq == 2
    assert 2 not in session.response_cache

    # INTERNAL transfer with unknown counterparty account must NOT consume seq=2
    with pytest.raises(ValidationError) as exc_cp:
        await seq_engine.submit_event(
            _make_transfer(
                session_id="S-1",
                seq=2,
                account_id="A-1",
                rail="INTERNAL",
                counterparty_account_id="A-MISSING",
            )
        )
    assert exc_cp.value.status_code == 400
    assert exc_cp.value.code == "UNKNOWN_ACCOUNT"
    assert session.next_expected_seq == 2

    # Out-of-order UNKNOWN_ACCOUNT must NOT buffer or start a gap timer
    with pytest.raises(ValidationError) as exc_ooo_acc:
        await seq_engine.submit_event(
            _make_transfer(session_id="S-1", seq=5, account_id="A-UNKNOWN")
        )
    assert exc_ooo_acc.value.code == "UNKNOWN_ACCOUNT"
    assert session.pending_events == {}
    assert session.gap_timer_handle is None

    # Valid INTERNAL transfer between known accounts at seq=2 succeeds cleanly
    res2 = await seq_engine.submit_event(
        _make_transfer(
            session_id="S-1",
            seq=2,
            account_id="A-1",
            rail="INTERNAL",
            counterparty_account_id="A-2",
        )
    )
    assert res2[0] == 200
    assert session.next_expected_seq == 3


@pytest.mark.asyncio
async def test_422_compilation_failed_consumes_seq_and_is_cached():
    calls: list[int] = []

    def proc(event: CanonicalEvent, session: SessionState) -> tuple[int, dict[str, Any]]:
        calls.append(event.seq)
        if event.type == EventType.SESSION_START:
            # Return 422 directly
            return (422, {"error": "COMPILATION_FAILED"})
        if event.type == EventType.RULES_UPDATE:
            # Raise CompilationError — sequencer must also convert & consume seq
            raise CompilationError("bad rule syntax")
        return (200, {"decision": "ACK"})

    sm = SessionManager()
    seq_engine = EventSequencer(sm, proc)

    start_evt = _make_session_start(session_id="S-422", gap_timeout_ms=80)
    r1 = await seq_engine.submit_event(start_evt)
    assert r1 == (422, {"error": "COMPILATION_FAILED"})

    session = sm.get_session("S-422")
    assert session is not None
    assert session.next_expected_seq == 2
    assert "A-1" in session.accounts  # Session and accounts retained

    # Duplicate SESSION_START returns exact cached 422 without re-running processor
    r1_dup = await seq_engine.submit_event(start_evt)
    assert r1_dup == (422, {"error": "COMPILATION_FAILED"})
    assert calls == [1]

    # RULES_UPDATE raising CompilationError consumes seq=2 and caches 422
    upd_evt = _make_event(session_id="S-422", seq=2, event_type=EventType.RULES_UPDATE)
    r2 = await seq_engine.submit_event(upd_evt)
    assert r2 == (422, {"error": "COMPILATION_FAILED"})
    assert session.next_expected_seq == 3

    r2_dup = await seq_engine.submit_event(upd_evt)
    assert r2_dup == (422, {"error": "COMPILATION_FAILED"})
    assert calls == [1, 2]

    # Subsequent event at seq=3 proceeds normally
    r3 = await seq_engine.submit_event(_make_event(session_id="S-422", seq=3))
    assert r3 == (200, {"decision": "ACK"})
    assert session.next_expected_seq == 4


@pytest.mark.asyncio
async def test_concurrent_independent_sessions_do_not_block_each_other():
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    await seq_engine.submit_event(_make_session_start(session_id="S-A", gap_timeout_ms=300))
    await seq_engine.submit_event(_make_session_start(session_id="S-B", gap_timeout_ms=300))

    # Session A stalls waiting for missing seq=2 (300ms gap timeout)
    task_a3 = asyncio.create_task(
        seq_engine.submit_event(_make_event(session_id="S-A", seq=3))
    )
    await asyncio.sleep(0.015)

    # Session B must complete immediately without waiting for Session A's gap timeout
    t0 = time.monotonic()
    res_b2 = await seq_engine.submit_event(_make_event(session_id="S-B", seq=2))
    res_b3 = await seq_engine.submit_event(_make_event(session_id="S-B", seq=3))
    b_elapsed = time.monotonic() - t0

    assert res_b2[0] == 200
    assert res_b3[0] == 200
    assert b_elapsed < 0.1  # Way faster than Session A's 300ms gap timeout
    assert not task_a3.done()

    # Wait for Session A to finish its gap timeout
    res_a3 = await task_a3
    assert res_a3[0] == 200


@pytest.mark.asyncio
async def test_default_1500ms_gap_timeout_semantics():
    """Verify default gap_timeout_ms is 1500ms and fills cleanly if missing seq arrives."""
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    # Omit gap_timeout_ms to verify default 1500ms
    await seq_engine.submit_event(_make_session_start(session_id="S-1500", gap_timeout_ms=None))
    session = sm.get_session("S-1500")
    assert session is not None
    assert session.config.gap_timeout_ms == 1500

    # seq=3 arrives before seq=2; seq=2 arrives 100ms later (well inside 1500ms window)
    t3 = asyncio.create_task(seq_engine.submit_event(_make_event(session_id="S-1500", seq=3)))
    await asyncio.sleep(0.1)
    assert not t3.done()  # Still buffered waiting for seq=2 (timer is 1500ms)

    await seq_engine.submit_event(_make_event(session_id="S-1500", seq=2))
    res3 = await t3
    assert res3[0] == 200
    assert log == [("S-1500", 1), ("S-1500", 2), ("S-1500", 3)]
    assert session.skipped_seqs == set()


@pytest.mark.asyncio
async def test_processor_exception_does_not_hang_pending_future_or_leak_lock():
    def flaky_proc(event: CanonicalEvent, session: SessionState) -> tuple[int, dict[str, Any]]:
        if event.seq == 3:
            raise RuntimeError("boom")
        return (200, {"seq": event.seq})

    sm = SessionManager()
    seq_engine = EventSequencer(sm, flaky_proc)

    await seq_engine.submit_event(_make_session_start(gap_timeout_ms=100))

    t3 = asyncio.create_task(seq_engine.submit_event(_make_event(seq=3)))
    await asyncio.sleep(0.015)
    await seq_engine.submit_event(_make_event(seq=2))

    with pytest.raises(RuntimeError, match="boom"):
        await t3

    # Session lock must not be leaked; subsequent seq=4 can still run.
    session = sm.get_session("S-1")
    assert session is not None
    assert not session.lock.locked()
    res4 = await seq_engine.submit_event(_make_event(seq=4))
    assert res4 == (200, {"seq": 4})


@pytest.mark.asyncio
async def test_session_start_payload_mismatch_and_non_seq1_on_existing_session():
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    await seq_engine.submit_event(_make_session_start(session_id="S-1", gap_timeout_ms=80))

    # Different SESSION_START payload at seq=1 -> 409 PAYLOAD_MISMATCH
    with pytest.raises(ConflictError) as exc_mismatch:
        await seq_engine.submit_event(
            _make_session_start(session_id="S-1", gap_timeout_ms=120)
        )
    assert exc_mismatch.value.status_code == 409
    assert exc_mismatch.value.code == "PAYLOAD_MISMATCH"

    # SESSION_START with seq=2 on existing session -> 400 INVALID_FIELD, does not consume seq=2
    with pytest.raises(ValidationError) as exc_seq2:
        await seq_engine.submit_event(_make_session_start(session_id="S-1", seq=2))
    assert exc_seq2.value.status_code == 400
    assert exc_seq2.value.code == "INVALID_FIELD"

    session = sm.get_session("S-1")
    assert session is not None
    assert session.next_expected_seq == 2


@pytest.mark.asyncio
async def test_cancelled_coalesced_waiter_does_not_cancel_shared_pending_future():
    log: list[tuple[str, int]] = []
    sm = SessionManager()
    seq_engine = EventSequencer(sm, _recording_processor(log))

    await seq_engine.submit_event(_make_session_start(gap_timeout_ms=200))

    evt3 = _make_transfer(seq=3, account_id="A-1", amount=1500)
    t_waiter1 = asyncio.create_task(seq_engine.submit_event(evt3))
    await asyncio.sleep(0.015)
    t_waiter2 = asyncio.create_task(seq_engine.submit_event(evt3))
    await asyncio.sleep(0.015)

    # Cancel first waiter; shared pending future must remain intact for waiter2
    t_waiter1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_waiter1

    await seq_engine.submit_event(_make_event(seq=2))
    res2 = await t_waiter2
    assert res2[0] == 200
    assert log == [("S-1", 1), ("S-1", 2), ("S-1", 3)]

