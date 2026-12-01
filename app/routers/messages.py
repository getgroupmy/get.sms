"""The API linked apps call, with their X-API-Key (or Authorization: Bearer)."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import service
from ..auth import require_client
from ..db import ApiClient, Device, Inbound, Message, Otp, get_db, iso

router = APIRouter(prefix="/v1", tags=["apps"])


class SendSms(BaseModel):
    to: str = Field(max_length=40, examples=["+60123456789"])
    body: str = Field(max_length=1600, examples=["Your driver Ali is 2 minutes away."])
    channel: str = Field("transactional", max_length=30,
                         description="otp, transactional, support or marketing: sets the queue order and is logged")
    external_ref: str | None = Field(None, max_length=200, description="Your own id, returned in webhooks")
    ttl_minutes: int | None = Field(None, ge=1, le=10080, description="Expire if not sent by then")
    device_id: str | None = Field(None, max_length=40, description="Send only from this phone")


class SendBatch(BaseModel):
    messages: list[SendSms] = Field(min_length=1, max_length=100)


class SendOtp(BaseModel):
    to: str = Field(max_length=40)
    length: int = Field(6, ge=4, le=8)
    ttl_seconds: int | None = Field(None, ge=60, le=3600)
    template: str | None = Field(None, max_length=300,
                                 description="Must contain {code}; may use {app} and {minutes}")
    external_ref: str | None = Field(None, max_length=200)


class VerifyOtp(BaseModel):
    code: str = Field(max_length=12)
    id: str | None = Field(None, max_length=40, description="The id /v1/otp answered")
    to: str | None = Field(None, max_length=40, description="Or the number: its newest code is checked")


def message_out(m: Message, with_body: bool = False) -> dict:
    out = {"id": m.id, "to": m.to_phone, "status": m.status, "channel": m.channel, "segments": m.segments,
           "external_ref": m.external_ref, "attempts": m.attempts, "error": m.error, "device_id": m.device_id,
           "created_at": iso(m.created_at), "sent_at": iso(m.sent_at), "expires_at": iso(m.expires_at),
           "finished_at": iso(m.finished_at)}
    if with_body:
        out["body"] = m.body
    return out


def inbound_out(i: Inbound) -> dict:
    return {"id": i.id, "from": i.from_phone, "body": i.body, "device_id": i.device_id,
            "received_at": iso(i.received_at), "created_at": iso(i.created_at)}


def _queue(db: Session, client: ApiClient, body: SendSms) -> Message:
    try:
        return service.enqueue(db, client=client, actor=f"client:{client.id}", to=body.to, body=body.body,
                               channel=body.channel, external_ref=body.external_ref, ttl_minutes=body.ttl_minutes,
                               device_id=body.device_id)
    except service.QueueError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post("/messages", status_code=202, summary="Queue one SMS")
def send(body: SendSms, db: Session = Depends(get_db), client: ApiClient = Depends(require_client)):
    m = _queue(db, client, body)
    db.flush()
    return message_out(m)


@router.post("/messages/batch", status_code=202, summary="Queue up to 100 SMS")
def send_batch(body: SendBatch, db: Session = Depends(get_db), client: ApiClient = Depends(require_client)):
    """All or nothing: one bad number refuses the whole batch, saying which."""
    out = []
    for n, item in enumerate(body.messages):
        try:
            out.append(_queue(db, client, item))
        except HTTPException as exc:
            raise HTTPException(exc.status_code, f"messages[{n}]: {exc.detail}") from exc
    db.flush()
    return {"messages": [message_out(m) for m in out]}


@router.get("/messages/{message_id}", summary="One SMS and its status")
def get_message(message_id: str, db: Session = Depends(get_db), client: ApiClient = Depends(require_client)):
    m = db.get(Message, message_id)
    if m is None or m.client_id != client.id:
        raise HTTPException(404, "message not found")
    return message_out(m)


@router.get("/messages", summary="Recent SMS of this app")
def list_messages(status: str | None = None, external_ref: str | None = None, limit: int = 50,
                  db: Session = Depends(get_db), client: ApiClient = Depends(require_client)):
    q = select(Message).where(Message.client_id == client.id)
    if status:
        q = q.where(Message.status == status)
    if external_ref:
        q = q.where(Message.external_ref == external_ref)
    rows = db.scalars(q.order_by(Message.created_at.desc()).limit(max(1, min(limit, 200))))
    return {"messages": [message_out(m) for m in rows]}


@router.delete("/messages/{message_id}", summary="Cancel an SMS no phone has taken yet")
def cancel_message(message_id: str, db: Session = Depends(get_db), client: ApiClient = Depends(require_client)):
    m = db.get(Message, message_id)
    if m is None or m.client_id != client.id:
        raise HTTPException(404, "message not found")
    if not service.cancel(db, m, f"client:{client.id}"):
        raise HTTPException(409, f"already {m.status}")
    return message_out(m)


@router.post("/otp", status_code=202, summary="Send a one-time code")
def otp_send(body: SendOtp, db: Session = Depends(get_db), client: ApiClient = Depends(require_client)):
    """The code itself never comes back: check what the user types with /v1/otp/verify."""
    try:
        o, m = service.otp_send(db, client, body.to, length=body.length, ttl_seconds=body.ttl_seconds,
                                template=body.template, external_ref=body.external_ref)
    except service.QueueError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    db.flush()
    return {"id": o.id, "to": o.to_phone, "expires_at": iso(o.expires_at), "message_id": m.id}


@router.post("/otp/verify", summary="Check a code the user typed")
def otp_verify(body: VerifyOtp, db: Session = Depends(get_db), client: ApiClient = Depends(require_client)):
    if not body.id and not body.to:
        raise HTTPException(422, "give the id from /v1/otp, or the number")
    try:
        return service.otp_verify(db, client, body.code, body.id, body.to)
    except service.QueueError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.get("/otp/{otp_id}", summary="Whether a code was used")
def otp_status(otp_id: str, db: Session = Depends(get_db), client: ApiClient = Depends(require_client)):
    o = db.get(Otp, otp_id)
    if o is None or o.client_id != client.id:
        raise HTTPException(404, "not found")
    m = db.get(Message, o.message_id) if o.message_id else None
    return {"id": o.id, "to": o.to_phone, "verified": o.verified_at is not None, "attempts": o.attempts,
            "expires_at": iso(o.expires_at), "message_status": m.status if m else None}


@router.get("/inbox", summary="SMS this app's phones received")
def inbox(since: datetime | None = None, limit: int = 50, db: Session = Depends(get_db),
          client: ApiClient = Depends(require_client)):
    if not client.receive_inbound:
        raise HTTPException(403, "this app does not take received SMS; turn it on in the console")
    q = select(Inbound)
    if client.device_ids:
        q = q.where(Inbound.device_id.in_(client.device_ids))
    if since is not None:
        q = q.where(Inbound.created_at > since.replace(tzinfo=None))
    rows = db.scalars(q.order_by(Inbound.created_at.desc()).limit(max(1, min(limit, 200))))
    return {"messages": [inbound_out(i) for i in rows]}


@router.get("/devices", summary="The phones that carry this app's SMS")
def devices(db: Session = Depends(get_db), client: ApiClient = Depends(require_client)):
    q = select(Device)
    if client.device_ids:
        q = q.where(Device.id.in_(client.device_ids))
    rows = db.scalars(q.order_by(Device.created_at)).all()
    return {"devices": [{"id": d.id, "label": d.label, "sim_number": d.sim_number, "online": service.is_online(d),
                         "enabled": d.enabled, "last_seen_at": iso(d.last_seen_at)} for d in rows]}


@router.get("/me", summary="This app, its limit and today's use")
def me(db: Session = Depends(get_db), client: ApiClient = Depends(require_client)):
    return {"id": client.id, "name": client.name, "daily_limit": client.daily_limit,
            "sent_today": service.sent_today(db, client.id), "receive_inbound": client.receive_inbound,
            "webhook": bool(client.webhook_url)}
