"""Where Bulk360 sends delivery reports: {public_url}/bulk360/dn/{SMS_BULK360_DN_TOKEN}.

Bulk360 signs nothing, so the long random token in the address is what keeps others from
faking reports. A wrong token (or none set) answers 404, as if the address did not exist.
"""
from __future__ import annotations

import logging
import re
import secrets
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from .. import bulk360
from ..db import session_scope

router = APIRouter(tags=["bulk360"])
_TOKEN_IN_PATH = re.compile(r"(/bulk360/(?:dn|mo)/)[^/?\s\"]+")


class HideToken(logging.Filter):
    """The token is the only thing that keeps others from faking delivery reports: never log it.
    uvicorn's access log passes the path as one of its arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and any("/bulk360/" in str(a) for a in record.args):
            record.args = tuple(_TOKEN_IN_PATH.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.msg, str) and "/bulk360/" in record.msg:
            record.msg = _TOKEN_IN_PATH.sub(r"\1***", record.msg)
        return True


logging.getLogger("uvicorn.access").addFilter(HideToken())


async def _params(request: Request) -> dict:
    """The query string, plus a form or JSON body for a POST."""
    params: dict = {k: str(v) for k, v in request.query_params.items()}
    if request.method == "POST":
        try:
            if "json" in request.headers.get("content-type", ""):
                body = await request.json()
                params |= {k: str(v) for k, v in body.items()} if isinstance(body, dict) else {}
            else:  # application/x-www-form-urlencoded, read directly (no python-multipart needed)
                raw = (await request.body()).decode("utf-8", errors="replace")
                params |= dict(parse_qsl(raw, keep_blank_values=True))
        except Exception:  # noqa: BLE001 - a malformed body is just no extra fields
            pass
    return params


def _handle(p: dict) -> bool:
    with session_scope() as db:
        m = bulk360.delivery_report(db, p.get("msgid"), p.get("status"), p.get("error-code") or p.get("error_code"),
                                    p.get("msisdn"), p.get("operator"))
        return m is not None


@router.api_route("/bulk360/dn/{token}", methods=["GET", "POST"], include_in_schema=False)
async def delivery_report(token: str, request: Request):
    want = await run_in_threadpool(bulk360.dn_token)
    if not want or not secrets.compare_digest(token.encode(), want.encode()):
        raise HTTPException(404, "Not Found")
    params = await _params(request)
    matched = await run_in_threadpool(_handle, params)
    # Always 200: an unknown msgid is not something Bulk360 can fix by sending it again.
    return {"ok": True, "matched": matched}


def _handle_incoming(p: dict) -> str:
    with session_scope() as db:
        return bulk360.incoming(db, p)


@router.api_route("/bulk360/mo/{token}", methods=["GET", "POST"], include_in_schema=False)
async def incoming_message(token: str, request: Request):
    """Bulk360's Incoming Message Hook (2-way SMS): someone texted the Bulk360 number."""
    want = await run_in_threadpool(bulk360.mo_token)
    if not want or not secrets.compare_digest(token.encode(), want.encode()):
        raise HTTPException(404, "Not Found")
    params = await _params(request)
    result = await run_in_threadpool(_handle_incoming, params)
    return {"ok": True, "result": result}  # 200 always: sending it again would not change anything
