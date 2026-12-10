"""Per-session event sequencer with out-of-order buffering, gap timer, and idempotency.

Coordinates strictly sequential per-session execution by ``seq = 1..N`` while
allowing independent ``session_id`` streams to progress concurrently.

Dependency rule: Imports only stdlib, ``app.state.models``, ``app.core.session_manager``,
and ``app.core.idempotency``.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Awaitable, Callable, Optional, Union

from app.core.idempotency import check_idempotency_and_stale
from app.core.session_manager import SessionManager
from app.state.models import (
    CanonicalEvent,
    CompilationError,
    EventType,
    PendingEventEntry,
    ResponseCacheEntry,
    SessionState,
    ValidationError,
)

EventResponse = tuple[int, dict[str, Any]]
ProcessorFn = Callable[
    [CanonicalEvent, SessionState],
    Union[EventResponse, Awaitable[EventResponse]],
]


class EventSequencer:
    """Orders and dispatches events per session according to the Night Watch protocol."""

    def __init__(
        self,
        session_manager: SessionManager,
        processor: ProcessorFn,
        *,
        max_wait_seconds: float = 7.5,
    ) -> None:
        self._session_manager = session_manager
        self._processor = processor
        self._max_wait_seconds = max_wait_seconds
        self._background_tasks: set[asyncio.Task[Any]] = set()

    @property
    def session_manager(self) -> SessionManager:
        return self._session_manager

    async def submit_event(self, event: CanonicalEvent) -> EventResponse:
        """Submit a validated ``CanonicalEvent`` and return ``(status_code, body)``."""
        if event.type == EventType.SESSION_START:
            return await self._handle_session_start(event)
        return await self._handle_non_start_event(event)

    async def _handle_session_start(self, event: CanonicalEvent) -> EventResponse:
        session = self._session_manager.get_session(event.session_id)

        if session is None:
            if event.seq != 1:
                raise ValidationError("INVALID_FIELD", "SESSION_START must have seq=1")
            # Synchronous creation before awaiting lock prevents duplicate creation races
            # on the single-threaded asyncio event loop.
            session = self._session_manager.create_session_from_start(event)

        pending_future: Optional[asyncio.Future[EventResponse]] = None
        async with session.lock:
            existing = check_idempotency_and_stale(session, event)
            if isinstance(existing, ResponseCacheEntry):
                return (existing.status_code, existing.body)
            if isinstance(existing, PendingEventEntry):
                pending_future = existing.future
            else:
                if event.seq != 1:
                    raise ValidationError("INVALID_FIELD", "SESSION_START must have seq=1")
                self._cancel_gap_timer(session)
                result = await self._execute_single_event(session, event)
                await self._drain_contiguous_pending(session)
                self._arm_gap_timer_if_needed(session)
                return result

        assert pending_future is not None
        return await self._await_pending_future(pending_future)

    async def _handle_non_start_event(self, event: CanonicalEvent) -> EventResponse:
        # 400 UNKNOWN_SESSION must fail before touching any state.
        session = self._session_manager.require_session(event)

        pending_future: Optional[asyncio.Future[EventResponse]] = None
        async with session.lock:
            # 1. Check idempotency / payload mismatch / pending duplicate / stale seq.
            existing = check_idempotency_and_stale(session, event)
            if isinstance(existing, ResponseCacheEntry):
                return (existing.status_code, existing.body)
            if isinstance(existing, PendingEventEntry):
                pending_future = existing.future
            else:
                # 2. Validate money-event accounts BEFORE consuming seq or queueing.
                self._session_manager.validate_event_accounts(session, event)

                # 3. In-order execution vs out-of-order buffering.
                if event.seq == session.next_expected_seq:
                    self._cancel_gap_timer(session)
                    result = await self._execute_single_event(session, event)
                    await self._drain_contiguous_pending(session)
                    self._arm_gap_timer_if_needed(session)
                    return result

                # event.seq > session.next_expected_seq
                loop = asyncio.get_running_loop()
                future: asyncio.Future[EventResponse] = loop.create_future()
                session.pending_events[event.seq] = PendingEventEntry(
                    event=event,
                    future=future,
                )
                self._arm_gap_timer_if_needed(session)
                pending_future = future

        assert pending_future is not None
        return await self._await_pending_future(pending_future)

    async def _execute_single_event(
        self,
        session: SessionState,
        event: CanonicalEvent,
    ) -> EventResponse:
        """Invoke processor for ``event`` (caller holds ``session.lock``).

        Caches both 200 and 422 ``COMPILATION_FAILED`` responses and advances
        ``session.next_expected_seq += 1``. Does NOT consume ``seq`` on 400
        ``ValidationError``.
        """
        try:
            maybe_result = self._processor(event, session)
            if inspect.isawaitable(maybe_result):
                status_code, body = await maybe_result
            else:
                status_code, body = maybe_result
        except CompilationError as exc:
            # 422 COMPILATION_FAILED DOES consume the seq turn and is cached for idempotency.
            status_code, body = exc.status_code, exc.to_body()

        session.response_cache[event.seq] = ResponseCacheEntry(
            seq=event.seq,
            canonical_payload_json=event.canonical_payload_json,
            status_code=status_code,
            body=body,
        )
        session.processed_events_by_seq[event.seq] = event
        session.next_expected_seq += 1
        return (status_code, body)

    async def _drain_contiguous_pending(self, session: SessionState) -> None:
        """Drain and execute all pending events contiguous with ``next_expected_seq``.

        Caller must hold ``session.lock``. Every popped pending future is guaranteed
        to be resolved (with either a result or an exception) so waiters never hang.
        """
        while session.next_expected_seq in session.pending_events:
            seq = session.next_expected_seq
            pending = session.pending_events.pop(seq)
            try:
                result = await self._execute_single_event(session, pending.event)
            except BaseException as exc:
                if not pending.future.done():
                    pending.future.set_exception(exc)
                # Advance past a non-recoverable processor failure on a buffered event
                # only if it wasn't a 400 ValidationError; stop draining on unexpected error
                # would leave later futures hanging, so keep next_expected_seq consistent.
                if not isinstance(exc, ValidationError):
                    session.next_expected_seq += 1
                continue

            if not pending.future.done():
                pending.future.set_result(result)

    def _arm_gap_timer_if_needed(self, session: SessionState) -> None:
        """Ensure exactly one gap timer is running for ``session.next_expected_seq``
        when ``session.pending_events`` is non-empty.

        Does NOT reset an already-running timer for the same ``next_expected_seq``.
        """
        if not session.pending_events:
            self._cancel_gap_timer(session)
            return

        target_seq = session.next_expected_seq
        if (
            session.gap_timer_handle is not None
            and session.gap_timer_target_seq == target_seq
            and not session.gap_timer_handle.cancelled()
        ):
            return

        self._cancel_gap_timer(session)
        loop = asyncio.get_running_loop()
        timeout_seconds = max(0.0, session.config.gap_timeout_ms / 1000.0)
        session.gap_timer_target_seq = target_seq
        session.gap_timer_handle = loop.call_later(
            timeout_seconds,
            self._schedule_gap_timeout_task,
            session,
            target_seq,
        )

    def _cancel_gap_timer(self, session: SessionState) -> None:
        """Cancel any active gap timer on ``session``."""
        if session.gap_timer_handle is not None:
            session.gap_timer_handle.cancel()
            session.gap_timer_handle = None
        session.gap_timer_target_seq = None

    def _schedule_gap_timeout_task(self, session: SessionState, expected_seq: int) -> None:
        """Schedule the async gap-timeout handler from the event loop timer callback."""
        task = asyncio.create_task(self._on_gap_timeout(session, expected_seq))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _on_gap_timeout(self, session: SessionState, expected_seq: int) -> None:
        """Skip missing sequence numbers on timeout and drain newly contiguous events."""
        async with session.lock:
            if session.next_expected_seq != expected_seq or not session.pending_events:
                return

            if session.gap_timer_target_seq == expected_seq:
                session.gap_timer_handle = None
                session.gap_timer_target_seq = None

            # Skip all contiguous missing seqs up to the lowest pending seq so a
            # multi-seq gap (e.g. 2 & 3 missing when 4 arrives) resolves in one timeout.
            lowest_pending = min(session.pending_events.keys())
            while session.next_expected_seq < lowest_pending:
                session.skipped_seqs.add(session.next_expected_seq)
                session.next_expected_seq += 1

            await self._drain_contiguous_pending(session)
            self._arm_gap_timer_if_needed(session)

    async def _await_pending_future(
        self,
        future: asyncio.Future[EventResponse],
    ) -> EventResponse:
        """Await a shared pending future without allowing one caller's timeout or
        cancellation to cancel the future for other coalesced duplicate callers.
        """
        if self._max_wait_seconds > 0:
            return await asyncio.wait_for(
                asyncio.shield(future),
                timeout=self._max_wait_seconds,
            )
        return await asyncio.shield(future)

    def cancel_all_timers(self) -> None:
        """Cancel all active gap timers across all sessions (for graceful shutdown)."""
        for session_id in self._session_manager.list_session_ids():
            session = self._session_manager.get_session(session_id)
            if session is not None:
                self._cancel_gap_timer(session)
