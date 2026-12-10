# Night Watch — Byte City

**RUET CSE Fest 2K27 AI Hackathon**

Night Watch is a deterministic, real-time banking fraud decisioning and rule-evaluation service built for **Byte City**. It exposes a low-latency HTTP API (`GET /health`, `POST /decide`) that maintains isolated per-session ledgers, enforces strict sequence ordering with out-of-order buffering and idempotency, compiles constrained-English fraud rules into executable ASTs, computes temporal behavioral features, and executes the 7-step banking decision pipeline.

---

## Architecture & Module Layout

Night Watch enforces a strictly one-directional dependency architecture:

```text
API (app/api, app/main.py)
  └── Core (app/core)
        └── Domain (app/rules, app/features, app/banking)
              └── State (app/state/models.py)
```

Domain modules (`app/rules`, `app/features`, `app/banking`) never import FastAPI or `app/api`.

```text
.
├── app/
│   ├── main.py                      # FastAPI application entrypoint
│   ├── api/
│   │   ├── health.py                # GET /health endpoint
│   │   └── decide.py                # POST /decide endpoint
│   ├── core/
│   │   ├── request_validation.py    # Stateless HTTP 400 request validation
│   │   ├── session_manager.py       # Isolated per-session state lifecycle
│   │   ├── idempotency.py           # Duplicate detection & payload mismatch checks
│   │   ├── event_sequencer.py       # seq 1..N ordering, 1500ms gap buffer, coalescing
│   │   ├── event_router.py          # Event dispatch across lifecycle, rules & banking
│   │   └── response_builder.py      # ACK, money decision, facts & explanation formatting
│   ├── rules/
│   │   ├── ast_schema.py            # Typed rule AST definitions
│   │   ├── compiler.py              # Constrained-English rule compiler
│   │   ├── evaluator.py             # Deterministic AST evaluator
│   │   └── policy.py                # Multi-rule outcome precedence policy
│   ├── features/
│   │   ├── keyword_registry.py      # Single source of truth for feature & fact keywords
│   │   ├── builtins.py              # Built-in event & counterparty facts
│   │   └── feature_engine.py        # On-demand temporal feature calculation & history
│   ├── banking/
│   │   ├── ledger.py                # Integer Taka accounting, holds, transfers, capacity
│   │   ├── decision_pipeline.py     # 7-step money decision pipeline & freeze logic
│   │   └── analyst_verdict.py       # Analyst FRAUD/LEGIT hold resolution & fraud tagging
│   └── state/
│       └── models.py                # CanonicalEvent and SessionState models
├── scripts/
│   └── replay_night0.py             # Night 0 fixture replay & verification script
├── tests/
│   ├── api/                         # Validation & health endpoint tests
│   ├── banking/                     # Ledger, hold capacity, verdict & freeze tests
│   ├── features/                    # Feature computation & keyword registry tests
│   ├── protocol/                    # Ordering, gap timeout, idempotency & stale seq tests
│   ├── rules/                       # Compiler & evaluator unit tests
│   ├── integration/                 # Night 0 end-to-end & concurrency tests
│   └── fixtures/
│       └── Night_Watch_Night_0.json # Official Night 0 reference scenario
├── docs/
│   ├── api_contract.md              # HTTP contract & error codes
│   ├── deployment.md                # Production deployment & submission checklist
│   ├── event_protocol.md            # Sequencing, buffering & idempotency spec
│   ├── feature_registry.md          # Feature definitions & time windows
│   ├── interfaces.md                # Canonical module contracts
│   ├── ledger_semantics.md          # 7-step banking pipeline & Taka accounting
│   ├── rule_compiler.md             # Rule grammar, AST & compilation rules
│   ├── specification_matrix.md      # Traceability matrix to official specs
│   └── test_report.md               # Verification & QA report
├── Dockerfile
├── .env.example
└── requirements.txt
```

---

## Setup & Local Run

### Prerequisites

- Python 3.12+

### 1. Create a virtual environment and install dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

### 2. Configure environment (optional)

Copy `.env.example` if you want to customize local settings (no secrets are needed):

```bash
cp .env.example .env
```

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8000` | Port Uvicorn binds to |
| `LOG_LEVEL` | `INFO` | Logging verbosity |

### 3. Run the server (single worker required)

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

> **Important:** Always run with `--workers 1`. Session state, sequence buffers, and idempotency caches are maintained in-memory per process.

Verify the server is live:

```bash
curl http://localhost:8000/health
# {"status":"ok"}
```

---

## Testing & Night 0 Replay

### Run the full test suite

```bash
pytest
```

Run with verbose output:

```bash
pytest -v
```

### Replay Night 0 against a running server

Start the server in one terminal (`uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1`), then run the Night 0 replay script in another:

```bash
python scripts/replay_night0.py
```

To target a deployed URL instead of localhost, pass the base URL as configured in `scripts/replay_night0.py` (see script `--help` for flags).

---

## API Contract Summary

### `GET /health`

Health-check endpoint used by orchestrators and the evaluation harness (90s startup health check window).

- **Response (`200 OK`)**:
  ```json
  {"status": "ok"}
  ```

### `POST /decide`

Processes a single JSON event for a given `(session_id, seq)` synchronously within the 8-second per-request budget.

#### Protocol Guarantees
- **Session Isolation:** Each `session_id` has completely independent ledger, ruleset, feature history, and sequence state.
- **Strict Ordering (`seq = 1..N`):** Events are processed strictly by `seq`, never by `received_at`. Out-of-order arrivals are buffered up to `gap_timeout_ms = 1500` ms before skipping a missing `seq`.
- **Idempotency:** Retried `(session_id, seq)` with an identical payload returns the exact stored HTTP status and response body (including coalescing concurrent duplicates while buffered).

#### Response Shapes
- **Non-money events (`200 OK` ACK):**
  ```json
  {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": []
  }
  ```
- **Money events (`200 OK`):** Returns `decision` (`APPROVE`, `HOLD`, or `DECLINE`), `reason_codes`, `matched_rules`, `actions`, `balance_after` (integer Taka), `explanation`, and (when rule evaluation runs) `facts` containing only built-in facts and `f.*` features referenced by enabled rules.

#### Error Codes
| Status | Error Code(s) | State Effect |
|---|---|---|
| `400 Bad Request` | `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT` | Changes no state; not stored; does not consume `seq`. |
| `409 Conflict` | `PAYLOAD_MISMATCH`, `STALE_SEQ` | Changes no state; returned for conflicting duplicate payload or arrival after a skipped `seq`. |
| `422 Unprocessable Entity` | `COMPILATION_FAILED` | **Consumes `seq`**. On `SESSION_START`, keeps session/accounts with default ruleset; on `RULES_UPDATE`, keeps previous active ruleset. |

---

## Deployment

### Docker (Local / Container Runtime)

Build and run the container:

```bash
docker build -t night-watch .
docker run --rm -p 8000:8000 -e PORT=8000 night-watch
```

### Cloud Hosting (Render, Railway, Fly.io, Google Cloud Run)

Night Watch is container-ready for **Render**, **Railway**, **Fly.io**, and **Google Cloud Run**.

Critical production constraints:
1. **Single Replica + Single Worker:** Deploy **1 instance/replica** running **1 Uvicorn worker** (`--workers 1`). Horizontal scaling or multi-worker processes will split a session's in-memory state across processes and break `seq` ordering and idempotency.
2. **Dynamic `$PORT` Binding:** The `Dockerfile` automatically binds to `${PORT:-8000}` on `0.0.0.0`.
3. **Ephemeral In-Memory State:** All session state is stored in RAM (no external database). Container restarts clear active sessions, so configure your host to stay always-on (no scale-to-zero / idle sleep) across the 48-hour evaluation window.

See [docs/deployment.md](docs/deployment.md) for step-by-step platform guides and the full pre-submission checklist.

---

## Disclosures (Rulebook §4.1)

### Open-Source Libraries & Frameworks

| Package | Purpose | License |
|---|---|---|
| [FastAPI](https://fastapi.tiangolo.com/) | Web framework & HTTP routing | MIT |
| [Uvicorn](https://www.uvicorn.org/) | ASGI server | BSD-3-Clause |
| [Pydantic](https://docs.pydantic.dev/) | Data models & validation utilities | MIT |
| [HTTPX](https://www.python-httpx.org/) | HTTP client for testing & Night 0 replay | BSD-3-Clause |
| [pytest](https://docs.pytest.org/) & [pytest-asyncio](https://pytest-asyncio.readthedocs.io/) | Unit and async integration testing | MIT / Apache-2.0 |

### AI Coding Assistant Disclosure

In accordance with Rulebook §4.1, the following AI-assisted
tools were used during the development of Night Watch:

- Google Antigravity
- Google Gemini
- Anthropic Claude

These tools assisted with software development activities,
including architecture design, code implementation,
debugging, testing, and documentation.

The final implementation was evaluated against the official
Night Watch Problem Statement and Night 0 reference fixture.
