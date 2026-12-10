"""Idempotency, payload-mismatch, pending-duplicate, and stale-seq checks.

Dependency rule: Imports only stdlib and ``app.state.models``.
"""

from __future__ import annotations

from typing import Optional, Union

from app.state.models import (
    CanonicalEvent,
    ConflictError,
    PendingEventEntry,
    ResponseCacheEntry,
    SessionState,
)


def check_idempotency_and_stale(
    session: SessionState,
    event: CanonicalEvent,
) -> Optional[Union[ResponseCacheEntry, PendingEventEntry]]:
    """Inspect ``session`` for duplicate, conflicting, or stale ``event.seq``.

    Evaluation order (must be called under ``session.lock``):
    1. Processed cache (``session.response_cache``):
       - Exact same ``canonical_payload_json`` -> return ``ResponseCacheEntry``.
       - Different payload -> raise ``ConflictError("PAYLOAD_MISMATCH")`` (409).
    2. Pending buffer (``session.pending_events``):
       - Exact same ``canonical_payload_json`` -> return ``PendingEventEntry`` so
         the caller coalesces onto ``pending.future`` without double-queueing.
       - Different payload -> raise ``ConflictError("PAYLOAD_MISMATCH")`` (409).
    3. Skipped or behind ``next_expected_seq``:
       - ``event.seq in session.skipped_seqs`` or ``event.seq < session.next_expected_seq``
         -> raise ``ConflictError("STALE_SEQ")`` (409).
    4. Fresh event -> return ``None``.
    """
    cached = session.response_cache.get(event.seq)
    if cached is not None:
        if cached.canonical_payload_json == event.canonical_payload_json:
            return cached
        raise ConflictError(
            "PAYLOAD_MISMATCH",
            f"Duplicate seq={event.seq} in session={session.session_id!r} with different payload",
        )

    pending = session.pending_events.get(event.seq)
    if pending is not None:
        if pending.event.canonical_payload_json == event.canonical_payload_json:
            return pending
        raise ConflictError(
            "PAYLOAD_MISMATCH",
            f"Duplicate pending seq={event.seq} in session={session.session_id!r} with different payload",
        )

    if event.seq in session.skipped_seqs or event.seq < session.next_expected_seq:
        raise ConflictError(
            "STALE_SEQ",
            f"Stale seq={event.seq} in session={session.session_id!r} "
            f"(next_expected_seq={session.next_expected_seq})",
        )

    return None
