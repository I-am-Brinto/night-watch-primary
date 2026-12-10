import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.sequencer import Session
from app.validation import validate

app = FastAPI(title="Night Watch")
sessions = {}
MONEY = {"TRANSFER", "CARD_TXN", "MFS_CASHOUT", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN"}


def handle(event):
    if event["type"] in MONEY:
        return 501, {"error": "NOT_IMPLEMENTED"}
    return 200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def reject_constant(_):
    raise ValueError("invalid JSON constant")


def fail(code):
    return JSONResponse({"error": code}, status_code=400)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    try:
        event = json.loads(await request.body(), parse_constant=reject_constant)
    except (ValueError, RecursionError):
        return fail("MALFORMED_JSON")
    if not isinstance(event, dict):
        return fail("MALFORMED_JSON")
    code = validate(event)
    if code:
        return fail(code)
    session = sessions.get(event["session_id"])
    if session is None:
        if event["type"] != "SESSION_START":
            return fail("UNKNOWN_SESSION")
        gap = event["config"].get("gap_timeout_ms")
        gap = gap if type(gap) is int and gap > 0 else 1500
        session = sessions[event["session_id"]] = Session(handle, gap)
    status, body = await session.submit(event)
    return JSONResponse(body, status_code=status)
