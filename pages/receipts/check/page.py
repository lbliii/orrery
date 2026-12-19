"""Read-only receipt signature check: no commerce or analytics effects."""

import json

from chirp import JSONResponse, Request
from chirp.middleware.csrf import get_csrf_token

from dogfood import verify_receipt


async def post(request: Request) -> JSONResponse:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 262144:
            return JSONResponse.from_value({"verified": False, "error": "too_large"}, status=413)
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except Exception:
        return JSONResponse.from_value({"verified": False, "error": "invalid_json"}, status=400)
    if not isinstance(body, dict):
        return JSONResponse.from_value({"verified": False, "error": "expected_object"}, status=400)
    payload = {
        key: value for key, value in body.items()
        if key not in ("payment_id", "price_per_call", "owner_id")
    }
    try:
        verified = verify_receipt(payload)
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        verified = False
    return JSONResponse.from_value(
        {"verified": verified is True}, headers={"Cache-Control": "no-store"}
    )


def get() -> JSONResponse:
    return JSONResponse.from_value(
        {"csrf_token": get_csrf_token()}, headers={"Cache-Control": "no-store"}
    )
