# Night Watch — HTTP API & Validation Contract

This document specifies the HTTP endpoints, request validation rules, error codes, and response shapes implemented in `app/api/` and `app/core/`.

## Endpoints

### `GET /health`
- **Handler:** `app/api/health.py`
- **Response:** `200 OK`
  ```json
  {"status": "ok"}
  ```

### `POST /decide`
- **Handler:** `app/api/decide.py`
- Reads the raw HTTP request body bytes (`await request.body()`), validates them via `validate_request_bytes(raw_body)` into a `CanonicalEvent`, and delegates to `request.app.state.submit_event(event)`.
- Any `NightWatchError` raised during validation or event processing is serialized as:
  ```json
  {"error": "<ERROR_CODE>"}
  ```
  with the exception's HTTP status code (`400`, `409`, or `422`).

---

## Request Envelope & Global Rules (`app/core/request_validation.py`)

Every event MUST be a JSON object (`dict`) with these required envelope fields:

| Field | Type | Constraints |
|---|---|---|
| `session_id` | `string` | Non-empty |
| `seq` | `integer` | Strict integer (`bool` rejected), `seq >= 1` |
| `ts` | `string` | Exact Dhaka timestamp `YYYY-MM-DDTHH:MM:SS+06:00` (whole seconds, valid calendar date/time) |
| `received_at` | `string` | Exact Dhaka timestamp `YYYY-MM-DDTHH:MM:SS+06:00` (whole seconds, valid calendar date/time) |
| `type` | `string` | One of the 15 official `EventType` values |

Global rules:
- **Strict JSON typing:** JSON booleans (`true`/`false`) are rejected wherever an integer is required, and integers are rejected wherever a boolean is required. Non-standard JSON constants (`NaN`, `Infinity`) are rejected as `MALFORMED_JSON`.
- **Unknown extra fields:** Any unlisted field on the top-level event or nested objects is ignored (PS §7.2).
- **Canonical payload serialization:** `canonical_payload_json` is computed via `json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)` for deterministic duplicate payload equality checking.

### Customer Object Schema
Required on `LOGIN`, `SIM_SWAP`, `DEVICE_CHANGE`, `PASSWORD_RESET`, `BENEFICIARY_ADD`, `SALARY_CREDIT`, `REMITTANCE_IN`, `TRANSFER`, `MFS_CASHOUT`, `CARD_TXN`, and `BILL_PAY`:

| Field | Type | Constraints |
|---|---|---|
| `id` | `string` | Non-empty |
| `segment` | `string` | `STUDENT \| SALARIED \| BUSINESS \| ELDERLY \| EXPAT_FAMILY \| GENERAL` |
| `age_band` | `string` | `18-25 \| 26-35 \| 36-45 \| 46-59 \| 60+` |
| `avg_monthly_out` | `integer` | `>= 0` |
| `home_geo` | `string` | Non-empty |
| `account_age_days` | `integer` | `>= 0` |
| `last_active_days` | `integer` | `>= 0` |

---

## Event-Specific Schemas (All 15 Types)

| `type` | Required Fields | Optional / Nullable Fields |
|---|---|---|
| `SESSION_START` | `config`: `{night_start, night_end (>= night_start), hold_capacity_per_hour >= 0, gap_timeout_ms >= 0, accounts: [{account_id, customer_id, balance >= 0}], rules: object}` | — |
| `SESSION_END` | *(none)* | — |
| `RULES_UPDATE` | `rules` (`object`) | — |
| `ANALYST_VERDICT` | `ref_seq` (`int >= 1`), `verdict` (`FRAUD \| LEGIT`) | — |
| `LOGIN` | `customer`, `device_id`, `geo`, `success` (`bool`) | — |
| `SIM_SWAP` | `customer` | — |
| `DEVICE_CHANGE` | `customer`, `old_device_id`, `new_device_id` | — |
| `PASSWORD_RESET` | `customer`, `device_id`, `method` | — |
| `BENEFICIARY_ADD` | `customer`, `beneficiary`: `{account_id, bank, name}` | — |
| `SALARY_CREDIT` | `customer`, `account_id`, `amount` (`int > 0`), `source` | — |
| `REMITTANCE_IN` | `customer`, `account_id`, `amount` (`int > 0`), `source_country` | — |
| `TRANSFER` | `customer`, `account_id`, `amount` (`int > 0`), `rail` (`NPSB \| BEFTN \| RTGS \| INTERNAL`), `device_id`, `geo`, `counterparty`: `{account_id, bank, name, first_seen}` (`first_seen` key required; value `null` or valid `YYYY-MM-DD`) | `memo` (`string \| null`, may be omitted) |
| `MFS_CASHOUT` | `customer`, `account_id`, `amount` (`int > 0`), `agent_id`, `geo` | `memo` (`string \| null`, may be omitted) |
| `CARD_TXN` | `customer`, `account_id`, `amount` (`int > 0`), `card_id`, `merchant`: `{id, category, country}`, `entry_mode` (`ONLINE \| POS`) | — |
| `BILL_PAY` | `customer`, `account_id`, `amount` (`int > 0`), `biller_category` | — |

---

## Error Codes

| HTTP Status | Error Code | Trigger |
|---|---|---|
| `400` | `MALFORMED_JSON` | Empty body, invalid UTF-8, invalid JSON syntax, `NaN`/`Infinity`, or top-level JSON value is not an object |
| `400` | `MISSING_FIELD` | Any required field is absent or `null` (except `counterparty.first_seen` where only key presence is required, and `memo` which is optional/nullable) |
| `400` | `UNKNOWN_TYPE` | `type` is a string not in the 15 official `EventType` values |
| `400` | `INVALID_FIELD` | Wrong JSON type, out-of-range integer, invalid enum value, malformed timestamp/date, or invalid nested structure |
| `400` | `UNKNOWN_SESSION` | Raised downstream by router when `session_id` has not started |
| `400` | `UNKNOWN_ACCOUNT` | Raised downstream by router when `account_id` is not registered in the session |
| `409` | `PAYLOAD_MISMATCH` | Duplicate `(session_id, seq)` with a different canonical payload |
| `409` | `STALE_SEQ` | Event arrived after its `seq` was already skipped due to gap timeout |
| `422` | `COMPILATION_FAILED` | Rule compilation failure on `SESSION_START` or `RULES_UPDATE` (consumes `seq`) |

---

## Response Shapes (`app/core/response_builder.py`)

### Non-Money ACK Response
```json
{
  "decision": "ACK",
  "reason_codes": ["NONE"],
  "matched_rules": [],
  "actions": []
}
```

### Money Event Response
```json
{
  "decision": "APPROVE | HOLD | DECLINE",
  "reason_codes": ["..."],
  "matched_rules": ["..."],
  "actions": ["..."],
  "balance_after": 65000,
  "explanation": "...",
  "facts": {}
}
```
`facts` is omitted when `facts is None` (e.g., short-circuit decisions before rule evaluation).

### Error Response
```json
{
  "error": "ERROR_CODE"
}
```
