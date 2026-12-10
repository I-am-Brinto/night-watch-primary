"""POST /decide endpoint for Night Watch (PS §5, §8)."""

from __future__ import annotations

import inspect
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.request_validation import validate_request_bytes
from app.state.models import NightWatchError

router = APIRouter()


@router.post("/decide")
async def decide(request: Request) -> JSONResponse:
    try:
        raw_body = await request.body()
        event = validate_request_bytes(raw_body)
        submit_event = request.app.state.submit_event
        result = submit_event(event)
        if inspect.isawaitable(result):
            status_code, body = await result
        else:
            status_code, body = result
        return JSONResponse(status_code=status_code, content=body)
    except NightWatchError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_body())
