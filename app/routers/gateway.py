"""What a paired phone (the get.sms Gateway app) calls, with its X-Device-Key.

Same shape as get.ride's gateway RPCs, so the app's engine is unchanged:
pair (gateway_pair), heartbeat (gateway_key_heartbeat), claim
(gateway_key_claim), report (gateway_key_report), receive (gateway_key_receive).
"""
from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import alerts, service
from ..auth import require_device
from ..db import Device, get_db

router = APIRouter(prefix="/gateway", tags=["gateway phones"])


class Pair(BaseModel):
    code: str = Field(max_length=20)
    device_id: str = Field(max_length=200, description="The app install's own id")
    label: str | None = Field(None, max_length=80)
    sim_number: str | None = Field(None, max_length=32)
    app_version: str | None = Field(None, max_length=40)


class PhoneStatus(BaseModel):
    """What the app reads about the phone; every field optional."""
    battery: int | None = Field(None, ge=0, le=100)
    charging: bool | None = None
    operator: str | None = Field(None, max_length=40)
    network_type: str | None = Field(None, max_length=20, description="2G, 3G, 4G, 5G, Wi-Fi calling")
    signal_level: int | None = Field(None, ge=0, le=4)
    signal_dbm: int | None = Field(None, ge=-150, le=0)
    internet: str | None = Field(None, max_length=20, description="wifi, mobile, ethernet, other, none")


class Heartbeat(BaseModel):
    label: str | None = Field(None, max_length=80)
    sim_number: str | None = Field(None, max_length=32)
    app_version: str | None = Field(None, max_length=40)
    app_build: int | None = Field(None, ge=0, le=2_100_000_000, description="The app's versionCode")
    app_cert: str | None = Field(None, pattern=r"^[0-9a-fA-F]{64}$", description="SHA-256 of its signing certificate")
    update_refused: int | None = Field(None, ge=1, le=2_100_000_000,
                                       description="A build it downloaded but found signed with another key")
    status: PhoneStatus | None = None


class Claim(BaseModel):
    limit: int = Field(10, ge=1, le=50)


class Report(BaseModel):
    id: str = Field(max_length=40)
    ok: bool
    error: str | None = Field(None, max_length=500)


class Receive(BaseModel):
    from_: str = Field(alias="from", max_length=64)
    body: str = Field("", max_length=5000)
    received_at: datetime | None = None


@router.post("/pair")
def pair(body: Pair, db: Session = Depends(get_db)):
    """A pairing code from the console in, this phone's device key out (once)."""
    return service.pair(db, body.code, body.device_id, body.label, body.sim_number, body.app_version)


@router.post("/heartbeat")
def heartbeat(body: Heartbeat, db: Session = Depends(get_db), d: Device = Depends(require_device)):
    out = service.heartbeat(db, d, body.label, body.sim_number, body.app_version, body.app_build,
                            body.app_cert, body.update_refused)
    if body.status is not None:
        alerts.phone_status(db, d, body.status.model_dump(exclude_none=True))
    return out


@router.post("/claim")
def claim(body: Claim, db: Session = Depends(get_db), d: Device = Depends(require_device)):
    # Field names as get.ride's sms_outbox rows, which the app reads.
    # The text gets "RM0 <brand>: " in front for Malaysian numbers.
    return [{"id": m.id, "channel": m.channel, "to_phone": m.to_phone, "body": service.phone_text(m),
             "attempts": m.attempts}
            for m in service.claim(db, d, body.limit)]


@router.post("/report")
def report(body: Report, db: Session = Depends(get_db), d: Device = Depends(require_device)):
    m = service.report(db, d, body.id, body.ok, body.error)
    return {"ok": True, "status": m.status if m else None}


@router.post("/receive")
def receive(body: Receive, db: Session = Depends(get_db), d: Device = Depends(require_device)):
    at = body.received_at
    if at is not None and at.tzinfo is not None:
        at = at.astimezone(UTC).replace(tzinfo=None)  # stored as naive UTC
    i = service.receive(db, d, body.from_, body.body, at)
    return {"id": i.id}
