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
    assert validate({**event, "customer": {}}) is None
    assert validate({**event, "type": "X"}) == "UNKNOWN_TYPE"
    assert validate({**event, "seq": True}) == "INVALID_FIELD"
