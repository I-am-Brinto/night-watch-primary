import asyncio
import json


def error(status, code):
    return status, {"error": code}


class Session:
    """
    Per-session event sequencer.

    Guarantees:
    - Sequential processing by seq.
    - Idempotent duplicate handling.
    - Payload mismatch detection.
    - Gap timeout and skipped-range tracking.
    - Stale event rejection.
    """

    def __init__(self, handler, gap_ms=1500):
        if type(gap_ms) is not int or gap_ms <= 0:
            raise ValueError("gap_ms must be a positive integer")

        self.handler = handler
        self.gap = gap_ms / 1000

        self.next_seq = 1
        self.done = {}
        self.pending = {}

        self.skipped_ranges = []

        self.timer = None
        self.timer_for = None

    @staticmethod
    def _serialize(event):
        return json.dumps(
            event,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )

    def _is_skipped(self, seq):
        return any(
            start <= seq <= end
            for start, end in self.skipped_ranges
        )

    async def submit(self, event):
        seq = event["seq"]
        payload = self._serialize(event)

        # Previously completed event.
        if seq in self.done:
            original_payload, original_response = self.done[seq]

            if original_payload != payload:
                return error(409, "PAYLOAD_MISMATCH")

            return original_response

        # Event already waiting for an earlier sequence.
        if seq in self.pending:
            original_payload, _, future = self.pending[seq]

            if original_payload != payload:
                return error(409, "PAYLOAD_MISMATCH")

            return await asyncio.shield(future)

        # A skipped or already-processed sequence cannot be reused.
        if seq < self.next_seq or self._is_skipped(seq):
            return error(409, "STALE_SEQ")

        future = asyncio.get_running_loop().create_future()

        self.pending[seq] = (payload, event, future)

        self._drain()

        return await asyncio.shield(future)

    def _cancel_timer(self):
        if self.timer is not None:
            self.timer.cancel()

        self.timer = None
        self.timer_for = None

    def _drain(self):
        while self.next_seq in self.pending:
            seq = self.next_seq

            payload, event, future = self.pending.pop(seq)

            try:
                result = self.handler(event)

                if not (
                    isinstance(result, tuple)
                    and len(result) == 2
                ):
                    result = error(500, "INTERNAL_ERROR")

            except Exception:
                result = error(500, "INTERNAL_ERROR")

            status, body = result

            if status != 400:
                # HTTP 200 and 422 consume the sequence.
                self.done[seq] = (payload, result)
                self.next_seq += 1

            # HTTP 400 must not consume the sequence.
            if not future.done():
                future.set_result(result)

            if status == 400:
                break

        # A previous gap timer is no longer relevant.
        if self.timer is not None:
            if not self.pending or self.timer_for != self.next_seq:
                self._cancel_timer()

        # Start one timer for the current missing sequence.
        if self.pending and self.timer is None:
            self.timer_for = self.next_seq

            loop = asyncio.get_running_loop()

            self.timer = loop.call_later(
                self.gap,
                self._give_up,
            )

    def _give_up(self):
        self.timer = None
        self.timer_for = None

        if not self.pending:
            return

        first_available = min(self.pending)

        if first_available > self.next_seq:
            self.skipped_ranges.append(
                (self.next_seq, first_available - 1)
            )

        self.next_seq = first_available

        self._drain()
