import asyncio

from app.sequencer import Session
from app.validation import validate


def test_order_duplicate_gap_and_stale():
    async def run():
        order = []

        def handler(event):
            order.append(event["seq"])
            return 200, {"seq": event["seq"]}

        s = Session(handler, gap_ms=50)
        await s.submit({"seq": 1})
        await asyncio.gather(s.submit({"seq": 3}), s.submit({"seq": 2}), s.submit({"seq": 3}))
        assert order == [1, 2, 3]
        await s.submit({"seq": 5})
        assert order == [1, 2, 3, 5]
        assert (await s.submit({"seq": 4}))[1] == {"error": "STALE_SEQ"}
        assert (await s.submit({"seq": 5, "x": 1}))[1] == {"error": "PAYLOAD_MISMATCH"}
        assert await s.submit({"seq": 2}) == (200, {"seq": 2})

    asyncio.run(run())


def test_validation():
    ts = "2026-12-10T20:00:00+06:00"
    event = {"session_id": "s", "seq": 1, "type": "SIM_SWAP", "ts": ts, "received_at": ts}
    assert validate(event) == "MISSING_FIELD"
    assert validate({
        **event,
        "customer": {
            "id": "C-001",
            "segment": "SALARIED",
            "age_band": "26-35",
            "account_age_days": 100,
            "last_active_days": 1,
            "avg_monthly_out": 30000,
            "home_geo": "Dhaka"
        }
    }) is None
    assert validate({**event, "type": "X"}) == "UNKNOWN_TYPE"
    assert validate({**event, "seq": True}) == "INVALID_FIELD"


def test_pending_duplicate_and_payload_mismatch():
    async def run():
        processed = []

        def handler(event):
            processed.append(event["seq"])
            return 200, {"seq": event["seq"]}

        s = Session(handler, gap_ms=100)

        first = asyncio.create_task(
            s.submit({"seq": 2, "value": "original"})
        )

        await asyncio.sleep(0)

        duplicate = asyncio.create_task(
            s.submit({"seq": 2, "value": "original"})
        )

        await asyncio.sleep(0)

        mismatch = await s.submit(
            {"seq": 2, "value": "different"}
        )

        assert mismatch == (409, {"error": "PAYLOAD_MISMATCH"})

        await s.submit({"seq": 1})

        assert await first == (200, {"seq": 2})
        assert await duplicate == (200, {"seq": 2})

        assert processed == [1, 2]

    asyncio.run(run())


def test_gap_timeout_records_skipped_sequence():
    async def run():
        processed = []

        def handler(event):
            processed.append(event["seq"])
            return 200, {"seq": event["seq"]}

        s = Session(handler, gap_ms=30)

        task = asyncio.create_task(
            s.submit({"seq": 3})
        )

        result = await asyncio.wait_for(task, timeout=1)

        assert result == (200, {"seq": 3})
        assert processed == [3]
        assert s.skipped_ranges == [(1, 2)]

        late = await s.submit({"seq": 1})

        assert late == (409, {"error": "STALE_SEQ"})

    asyncio.run(run())


def test_session_instances_are_isolated():
    async def run():
        first_processed = []
        second_processed = []

        first = Session(
            lambda e: (
                first_processed.append(e["seq"])
                or (200, {"session": "first"})
            )
        )

        second = Session(
            lambda e: (
                second_processed.append(e["seq"])
                or (200, {"session": "second"})
            )
        )

        a, b = await asyncio.gather(
            first.submit({"seq": 1}),
            second.submit({"seq": 1}),
        )

        assert a == (200, {"session": "first"})
        assert b == (200, {"session": "second"})

        assert first_processed == [1]
        assert second_processed == [1]

    asyncio.run(run())


def test_http_400_does_not_consume_sequence():
    async def run():
        attempts = []

        def handler(event):
            attempts.append(event["value"])

            if event["value"] == "invalid":
                return 400, {"error": "INVALID_FIELD"}

            return 200, {"decision": "ACK"}

        s = Session(handler, gap_ms=100)

        invalid = await s.submit({
            "seq": 1,
            "value": "invalid"
        })

        assert invalid == (400, {"error": "INVALID_FIELD"})
        assert s.next_seq == 1
        assert 1 not in s.done

        valid = await s.submit({
            "seq": 1,
            "value": "valid"
        })

        assert valid == (200, {"decision": "ACK"})
        assert s.next_seq == 2
        assert 1 in s.done

        assert attempts == ["invalid", "valid"]

    asyncio.run(run())


def test_http_422_consumes_sequence_and_is_cached():
    async def run():
        calls = []

        def handler(event):
            calls.append(event["seq"])
            return 422, {"error": "COMPILATION_FAILED"}

        s = Session(handler)

        first = await s.submit({"seq": 1})
        duplicate = await s.submit({"seq": 1})

        assert first == (422, {"error": "COMPILATION_FAILED"})
        assert duplicate == first
        assert s.next_seq == 2
        assert calls == [1]

    asyncio.run(run())
