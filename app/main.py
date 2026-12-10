import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.sequencer import Session
from app.session_manager import SessionManager
from app.validation import validate


app = FastAPI(title="Night Watch")

session_manager = SessionManager()

# One independent sequencer per session.
sequencers = {}


def reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def error_response(code, status=400):
    return JSONResponse(
        {"error": code},
        status_code=status,
    )


def ack_response():
    return 200, {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }


def create_handler(state):

    def handle(event):

        # SESSION_START has already initialized the state.
        if event["type"] == "SESSION_START":
            state.record_event(event)
            return ack_response()

        # Validate against existing session state.
        error = state.validate_event_context(event)

        if error:
            return 400, {"error": error}

        # Record only after successful stateful validation.
        state.record_event(event)

        # Real rule evaluation and money processing will be
        # integrated in the subsequent decision-engine stage.
        return ack_response()

    return handle


def initialize_session(event):
    session_id = event["session_id"]

    try:
        state = session_manager.create(event)
    except (ValueError, KeyError, TypeError):
        return None, None

    if state is None:
        return None, None

    sequencer = Session(
        handler=create_handler(state),
        gap_ms=state.gap_timeout_ms,
    )

    sequencers[session_id] = sequencer

    return state, sequencer


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):

    # Parse JSON safely.
    try:
        event = json.loads(
            await request.body(),
            parse_constant=reject_constant,
        )

    except (ValueError, RecursionError):
        return error_response("MALFORMED_JSON")

    if not isinstance(event, dict):
        return error_response("MALFORMED_JSON")

    # Static validation must happen before session mutation.
    validation_error = validate(event)

    if validation_error:
        return error_response(validation_error)

    session_id = event["session_id"]
    event_type = event["type"]

    state = session_manager.get(session_id)
    sequencer = sequencers.get(session_id)

    if state is None:

        if event_type != "SESSION_START":
            return error_response("UNKNOWN_SESSION")

        state, sequencer = initialize_session(event)

        if state is None or sequencer is None:
            return error_response("INVALID_FIELD")

    elif sequencer is None:
        return error_response("INTERNAL_ERROR", 500)

    # The sequencer controls ordering, duplicate handling,
    # stale events and HTTP 400/422 sequence semantics.
    status, body = await sequencer.submit(event)

    return JSONResponse(
        content=body,
        status_code=status,
    )
