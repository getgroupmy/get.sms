from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import select

from . import alerts, bulk360, service
from .auth import GatewayRefused, gateway_refused_handler
from .config import get_settings
from .db import Device, init_db, session_scope
from .routers import admin, download, gateway, messages, session
from .routers import bulk360 as bulk360_router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("getsms")
STATIC = Path(__file__).parent / "static"
VERSION = "1.0.0"
_stop = threading.Event()


def _background() -> None:
    while not _stop.is_set():
        try:
            service.housekeeping()
        except Exception:  # noqa: BLE001
            log.exception("housekeeping failed")
        try:
            alerts.tick()  # the hourly SMS report, once each hour
        except Exception:  # noqa: BLE001
            log.exception("hourly report failed")
        _stop.wait(30)


@asynccontextmanager
async def lifespan(_: FastAPI):
    get_settings()  # fail fast on bad configuration
    init_db()
    try:
        from . import system
        system.note_startup()  # an update made from the terminal shows in the changelog too
    except Exception:  # noqa: BLE001 - never block start-up on the change log
        log.exception("could not record the running version")
    _stop.clear()
    threading.Thread(target=_background, daemon=True).start()
    threading.Thread(target=bulk360.loop, args=(_stop,), daemon=True).start()  # idle unless set up
    yield
    _stop.set()
    bulk360.wake()


app = FastAPI(title="get.sms", version=VERSION, lifespan=lifespan,
              description="Self-hosted SMS gateway: Android phones with SIMs send and receive SMS for your apps.")
app.add_exception_handler(GatewayRefused, gateway_refused_handler)  # type: ignore[arg-type]

_origins = [o.strip() for o in get_settings().cors_origins.split(",") if o.strip()]
if _origins:
    app.add_middleware(CORSMiddleware, allow_origins=_origins, allow_methods=["*"], allow_headers=["*"])

app.include_router(messages.router)
app.include_router(gateway.router)
app.include_router(admin.router)
app.include_router(session.router)
app.include_router(download.router)
app.include_router(bulk360_router.router)


@app.get("/health", tags=["system"])
def health():
    """Up, and whether any phone can send right now (no secrets, no counts of messages).
    "service" names get.sms, so an installer or monitor can tell it from another program on the port."""
    with session_scope() as db:
        devices = db.scalars(select(Device)).all()
        online = sum(1 for d in devices if d.enabled and service.is_online(d))
    return {"service": "get.sms", "status": "ok" if online else "no_phone_online", "version": VERSION,
            "phones_online": online, "bulk360": bulk360.enabled()}


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/admin")


@app.get("/guide", include_in_schema=False)
def guide_page():
    return FileResponse(STATIC / "guide.html", headers={"Cache-Control": "no-cache"})


@app.get("/guide/meta", include_in_schema=False)
def guide_meta():
    """Live values the integration guide shows (no secrets)."""
    s = get_settings()
    return {"public_url": s.public_url, "default_country_code": s.default_country_code,
            "max_attempts": s.max_attempts, "default_ttl_minutes": s.default_ttl_minutes,
            "otp_ttl_seconds": s.otp_ttl_seconds, "otp_max_attempts": s.otp_max_attempts,
            "otp_resend_seconds": s.otp_resend_seconds, "poll_max_seconds": s.poll_max_seconds,
            "retention_days": s.retention_days, "channels": service.CHANNEL_PRIORITY}


@app.get("/admin", include_in_schema=False)
def admin_ui():
    # Reachable from the internet: never inside another site's frame, no referrer.
    return FileResponse(STATIC / "admin.html", headers={
        "Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "frame-ancestors 'none'", "X-Content-Type-Options": "nosniff"})
