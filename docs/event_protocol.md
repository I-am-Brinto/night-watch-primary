# Night Watch — Event Protocol, Session Isolation & Concurrency

## Overview

The protocol layer enforces strictly deterministic per-session event ordering (`seq = 1..N`), exact idempotency, out-of-order buffering with bounded gap timeouts, and full isolation between concurrent sessions (`session_id`).

### Modules

- `app/core/session_manager.py` — `SessionManager`, `validate_event_accounts`: session registry, `SESSION_START` state initialization, `400 UNKNOWN_SESSION` and `400 UNKNOWN_ACCOUNT` validation.
- `app/core/idempotency.py` — `check_idempotency_and_stale`: duplicate response replay, pending-duplicate coalescing, `409 PAYLOAD_MISMATCH`, and `409 STALE_SEQ`.
- `app/core/event_sequencer.py` — `EventSequencer`: per-session locking, ordered execution, out-of-order buffering, gap timer management, and safe future resolution.

---

## 1. Session Lifecycle & Isolation (`SessionManager`)

- Each `session_id` owns an independent `SessionState` with its own `asyncio.Lock`, sequence cursor (`next_expected_seq = 1`), `pending_events`, `skipped_seqs`, `gap_timer_handle`, `response_cache`, accounts, holds, ruleset, and history indexes.
- Independent sessions never contend on a shared lock; a session stalled on a missing sequence number does not block other sessions.
- `SESSION_START` (`seq = 1`) initializes:
  - `SessionConfig` (`night_start`, `night_end`, `hold_capacity_per_hour`, `gap_timeout_ms` defaulting to `1500`).
  - `AccountState` entries from `config.accounts` (`balance` / `opening_balance`, `available_balance = opening_balance`, `reserved_balance = 0`).
  - `customer_to_account` mapping.
  - `default_decision` / `default_reason` from `config.rules.default` (defaulting to `"APPROVE"` / `"NONE"`).

---

## 2. Error & Sequence Consumption Semantics

| HTTP Status | Error Code | Consumes `seq`? | State Mutation |
|---|---|---|---|
| `400` | `UNKNOWN_SESSION` | **No** | None |
| `400` | `UNKNOWN_ACCOUNT` | **No** | None (checked before buffering/timer) |
| `400` | `INVALID_FIELD` (`SESSION_START` with `seq != 1`) | **No** | None |
| `409` | `PAYLOAD_MISMATCH` | **No** | None |
| `409` | `STALE_SEQ` | **No** | None |
| `422` | `COMPILATION_FAILED` | **Yes** | Cached in `response_cache[seq]`; advances `next_expected_seq += 1`; `SESSION_START` keeps session & accounts |

Account validation (`validate_event_accounts`) checks:
- For all money events (`SALARY_CREDIT`, `REMITTANCE_IN`, `TRANSFER`, `MFS_CASHOUT`, `CARD_TXN`, `BILL_PAY`): `event.account_id` must exist in `session.accounts`.
- For `TRANSFER` with `rail == "INTERNAL"`: `counterparty.account_id` must also exist in `session.accounts`.

---

## 3. Idempotency & Stale Sequence Rules (`check_idempotency_and_stale`)

Evaluated under `session.lock` in exact priority order:

1. **Processed cache (`session.response_cache`)**:
   - Exact `canonical_payload_json` match -> return cached `(status_code, body)` (including cached `422 COMPILATION_FAILED`).
   - Different payload -> raise `409 PAYLOAD_MISMATCH`.
2. **Pending buffer (`session.pending_events`)**:
   - Exact `canonical_payload_json` match -> return existing `PendingEventEntry`; caller awaits `asyncio.shield(pending.future)` so duplicate pending deliveries coalesce and execute **once**.
   - Different payload -> raise `409 PAYLOAD_MISMATCH`.
3. **Skipped / behind cursor**:
   - `event.seq in session.skipped_seqs` or `event.seq < session.next_expected_seq` -> raise `409 STALE_SEQ`.
4. **Fresh event**: returns `None`.

---

## 4. Out-of-Order Buffering & Gap Timer (`EventSequencer`)

- **In-order (`event.seq == session.next_expected_seq`)**:
  1. Cancel any active gap timer for `next_expected_seq`.
  2. Execute processor, store `ResponseCacheEntry`, advance `next_expected_seq += 1`.
  3. Drain all contiguous pending events (`while session.next_expected_seq in session.pending_events`), resolving each pending `Future`.
  4. If higher non-contiguous pending events remain, arm a gap timer for the new `next_expected_seq`.
- **Out-of-order (`event.seq > session.next_expected_seq`)**:
  1. Create a `Future` and store `PendingEventEntry(event, future)` in `session.pending_events[event.seq]`.
  2. Ensure **one** gap timer (`asyncio.TimerHandle`) is armed for `session.next_expected_seq` with `gap_timeout_ms / 1000.0` seconds. Arriving higher events do **not** reset an already-running timer for the same `next_expected_seq`.
  3. Release `session.lock` and await `asyncio.shield(future)` (bounded by `max_wait_seconds`, default `7.5s` inside the 8s request budget). Using `asyncio.shield` prevents one cancelled coalesced caller from cancelling the shared future for other waiters.
- **Gap timeout (`_on_gap_timeout`)**:
  1. Acquires `session.lock` and verifies `session.next_expected_seq == expected_seq` and `session.pending_events` is non-empty.
  2. Marks all contiguous missing sequence numbers up to `min(session.pending_events.keys())` in `session.skipped_seqs` and advances `next_expected_seq`, resolving multi-seq gaps in a single timeout window.
  3. Drains newly contiguous pending events and resolves their futures.
  4. Re-arms a new gap timer if another higher gap remains.
- **Failure safety**: Any exception raised by the processor on a drained pending event is propagated via `future.set_exception(exc)` so no awaiting request ever hangs and `session.lock` is always released.
