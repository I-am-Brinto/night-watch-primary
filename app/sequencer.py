import asyncio
import json


def error(status, code):
    return status, {"error": code}


class Session:
    """Runs events in seq order. Single event loop, so no locks are needed."""

    def __init__(self, handler, gap_ms=1500):
        self.handler = handler
        self.gap = gap_ms / 1000
        self.next_seq = 1
        self.done = {}
        self.pending = {}
        self.timer = None
        self.timer_for = None

    async def submit(self, event):
        seq = event["seq"]
        payload = json.dumps(event, sort_keys=True)
        known = self.done.get(seq) or self.pending.get(seq)
        if known:
            if known[0] != payload:
                return error(409, "PAYLOAD_MISMATCH")
            if seq in self.done:
                return known[1]
            return await asyncio.shield(known[2])
        if seq < self.next_seq:
            return error(409, "STALE_SEQ")
        future = asyncio.get_running_loop().create_future()
        self.pending[seq] = (payload, event, future)
        self._drain()
        return await asyncio.shield(future)

    def _drain(self):
        while self.next_seq in self.pending:
            payload, event, future = self.pending.pop(self.next_seq)
            try:
                result = self.handler(event)
            except Exception:
                result = error(500, "INTERNAL_ERROR")
            self.done[self.next_seq] = (payload, result)
            future.set_result(result)
            self.next_seq += 1
        if self.timer and (not self.pending or self.timer_for != self.next_seq):
            self.timer.cancel()
            self.timer = None
        if self.pending and not self.timer:
            self.timer_for = self.next_seq
            self.timer = asyncio.get_running_loop().call_later(self.gap, self._give_up)

    def _give_up(self):
        self.timer = None
        if self.pending:
            self.next_seq = min(self.pending)
            self._drain()
