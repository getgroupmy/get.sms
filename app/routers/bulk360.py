"""Where Bulk360 sends delivery reports: {public_url}/bulk360/dn/{SMS_BULK360_DN_TOKEN}.

Bulk360 signs nothing, so the long random token in the address is what keeps others from
faking reports. A wrong token (or none set) answers 404, as if the address did not exist.
"""
from __future__ import annotations

import secrets

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from .. import bulk360
from ..config import get_settings
from ..db import session_scope

router = APIRouter(tags=["bulk360"])


def _handle(p: dict) -> bool:
    with session_scope() as db:
        m = bulk360.delivery_report(db, p.get("msgid"), p.get("status"), p.get("error-code") or p.get("error_code"),
                                    p.get("msisdn"), p.get("operator"))
        return m is not None


@router.api_route("/bulk360/dn/{token}", methods=["GET", "POST"], include_in_schema=False)
async def delivery_report(token: str, request: Request):
    want = get_settings().bulk360_dn_token
    if not want or not secrets.compare_digest(token.encode(), want.encode()):
        raise HTTPException(404, "Not Found")
    params: dict = {k: str(v) for k, v in request.query_params.items()}
    if request.method == "POST":
        try:
            if "json" in request.headers.get("content-type", ""):
                body = await request.json()
                params |= {k: str(v) for k, v in body.items()} if isinstance(body, dict) else {}
            else:
                params |= {k: str(v) for k, v in (await request.form()).items()}
        except Exception:  # noqa: BLE001 - a malformed body is just no extra fields
            pass
    matched = await run_in_threadpool(_handle, params)
    # Always 200: an unknown msgid is not something Bulk360 can fix by sending it again.
    return {"ok": True, "matched": matched}
