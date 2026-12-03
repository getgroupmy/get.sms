"""The console's API (/admin/api): phones, apps, the message log, inbox, users, audit."""
from __future__ import annotations

import re
import secrets
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, HttpUrl
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .. import alerts, bulk360, crypto, phones, service
from ..auth import hash_password, need, new_api_key, require_admin
from ..db import (
    AdminUser,
    ApiClient,
    AuditLog,
    Device,
    Inbound,
    Message,
    audit,
    get_db,
    iso,
    utcnow,
    verify_audit_chain,
)
from ..permissions import PERMISSIONS, ROLES, Ctx
from .messages import inbound_out, message_out

router = APIRouter(prefix="/admin/api", tags=["console"], dependencies=[Depends(require_admin)])


# --- scope: which apps (and their messages) this user may see ---------------------------------
def _own_client_ids(db: Session, ctx: Ctx) -> set[str] | None:
    """None = every app; otherwise the ids of apps this user created."""
    if ctx.sees_all:
        return None
    return set(db.scalars(select(ApiClient.id).where(ApiClient.created_by == ctx.owner_tag)))


def _client_for(db: Session, ctx: Ctx, cid: str) -> ApiClient:
    c = db.get(ApiClient, cid)
    if c is None or (not ctx.sees_all and c.created_by != ctx.owner_tag):
        raise HTTPException(404, "app not found")
    return c


def _message_for(db: Session, ctx: Ctx, mid: str) -> Message:
    m = db.get(Message, mid)
    ids = _own_client_ids(db, ctx)
    if m is None or (ids is not None and m.client_id not in ids and m.created_by != ctx.actor):
        raise HTTPException(404, "message not found")
    return m


# --- overview -----------------------------------------------------------------------------------
@router.get("/overview")
def overview(db: Session = Depends(get_db), ctx: Ctx = Depends(need("overview.view"))):
    return service.stats(db, _own_client_ids(db, ctx)) | {"public_url": service.get_settings().public_url}


# --- phones -------------------------------------------------------------------------------------
def _device_out(d: Device) -> dict:
    return {"id": d.id, "label": d.label, "sim_number": d.sim_number, "app_version": d.app_version,
            "enabled": d.enabled, "online": service.is_online(d), "last_seen_at": iso(d.last_seen_at),
            "paired_by": d.paired_by, "label_from_console": d.label_from_console,
            "created_at": iso(d.created_at), "sent": d.sent_count,
            "failed": d.failed_count, "received": d.received_count, "app_build": d.app_build,
            "update_available": service.app_update_for(d) is not None, "update_requested": d.update_requested,
            "update_state": service.update_state(d), "app_cert": d.app_cert,
            "status": d.status, "status_at": iso(d.status_at)}


# --- alerts and the hourly report (app/alerts.py) ------------------------------------------------
class AlertsIn(BaseModel):
    numbers: list[str] | None = Field(None, max_length=20)
    brand: str | None = Field(None, max_length=40)
    battery_on: bool | None = None
    battery_levels: list[int] | None = Field(None, max_length=20)
    report_on: bool | None = None


@router.get("/alerts")
def alerts_get(db: Session = Depends(get_db), _: Ctx = Depends(need("devices.view"))):
    return alerts.get(db) | {"timezone": service.get_settings().timezone}


@router.put("/alerts")
def alerts_put(body: AlertsIn, db: Session = Depends(get_db), ctx: Ctx = Depends(need("devices.manage"))):
    try:
        saved = alerts.save(db, body.model_dump(exclude_unset=True), ctx.actor)
    except alerts.AlertsError as exc:
        raise HTTPException(422, str(exc)) from exc
    return saved | {"timezone": service.get_settings().timezone}


@router.get("/alerts/report")
def alerts_report(db: Session = Depends(get_db), _: Ctx = Depends(need("devices.view"))):
    """This hour's report so far, as it would be sent."""
    return {"text": alerts.report_now(db)}


@router.post("/alerts/send")
def alerts_send(what: Literal["test", "report"], db: Session = Depends(get_db),
                ctx: Ctx = Depends(need("devices.manage"))):
    """A test SMS, or this hour's report so far, to the alert numbers now."""
    cfg = alerts.get(db)
    if not cfg["numbers"]:
        raise HTTPException(422, "no numbers to send to: add them and save first")
    text = alerts.report_now(db) if what == "report" else \
        "get.sms test: battery alerts and hourly reports for the gateway phones come to this number."
    n = alerts.send(db, cfg, text, "report" if what == "report" else "alert")
    audit(db, ctx.actor, "alerts.sent_now", detail=what)
    if not n:
        raise HTTPException(422, "nothing could be queued: check the brand name and that a phone or Bulk360 can send")
    return {"queued": n}


@router.get("/devices")
def devices(db: Session = Depends(get_db), _: Ctx = Depends(need("devices.view"))):
    return {"devices": [_device_out(d) for d in db.scalars(select(Device).order_by(Device.created_at))]}


class PairCode(BaseModel):
    label: str | None = Field(None, max_length=80)


@router.post("/devices/pair-code")
def pair_code(body: PairCode, db: Session = Depends(get_db), ctx: Ctx = Depends(need("devices.manage"))):
    """A code to type into the gateway app, good for a few minutes."""
    return service.new_pairing_code(db, ctx.owner_tag, body.label) | {"server": service.get_settings().public_url}


class DeviceEdit(BaseModel):
    label: str | None = Field(None, max_length=80)
    sim_number: str | None = Field(None, max_length=32)
    enabled: bool | None = None


@router.patch("/devices/{device_id}")
def edit_device(device_id: str, body: DeviceEdit, db: Session = Depends(get_db),
                ctx: Ctx = Depends(need("devices.manage"))):
    d = db.get(Device, device_id)
    if d is None:
        raise HTTPException(404, "phone not found")
    if body.label is not None:
        if body.label.strip():
            d.label, d.label_from_console = body.label.strip()[:80], True
        else:  # cleared: the phone's own name is used again from its next check-in
            d.label_from_console = False
    if body.sim_number is not None:
        d.sim_number = body.sim_number.strip()[:32] or None
    if body.enabled is not None:
        d.enabled = body.enabled
    audit(db, ctx.actor, "device.edited", d.id, body.model_dump_json(exclude_none=True))
    return _device_out(d)


@router.post("/devices/{device_id}/update")
def request_app_update(device_id: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("devices.manage"))):
    """The phone installs the app on /app at its next check-in (within a minute while online)."""
    d = db.get(Device, device_id)
    if d is None:
        raise HTTPException(404, "phone not found")
    if service.update_state(d) == "needs_reinstall":
        raise HTTPException(409, "this phone's app is signed with another key, so Android will not update it: "
                                 "uninstall the app on the phone, install it from /app and pair it again")
    if service.app_update_for(d) is None:
        raise HTTPException(409, "this phone already has the app on the download page (or there is none)")
    d.update_requested = True
    audit(db, ctx.actor, "device.update_requested", d.id, d.label)
    return _device_out(d)


@router.delete("/devices/{device_id}", status_code=204)
def remove_device(device_id: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("devices.manage"))):
    """Unpairs the phone: its key stops working at once. Its SMS in hand go back to the queue."""
    d = db.get(Device, device_id)
    if d is None:
        raise HTTPException(404, "phone not found")
    for m in db.scalars(select(Message).where(Message.device_id == d.id, Message.status == "sending")):
        m.status, m.device_id, m.claimed_at = "queued", None, None
    for c in db.scalars(select(ApiClient)):
        if d.id in (c.device_ids or []):
            c.device_ids = [x for x in c.device_ids if x != d.id]
    audit(db, ctx.actor, "device.removed", d.id, d.label)
    db.delete(d)


# --- apps -------------------------------------------------------------------------------------
class ClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    webhook_url: HttpUrl | None = None
    device_ids: list[str] = Field(default_factory=list, max_length=20)
    receive_inbound: bool = False
    sender_name: str | None = Field(None, max_length=40)
    brand_name: str | None = Field(None, max_length=40, description="SMS from the phones start with RM0 <brand>:")
    daily_limit: int | None = Field(None, ge=1, le=1_000_000)
    route: Literal["phones", "bulk360", "fallback"] = "phones"
    bulk360_account_id: str | None = Field(None, max_length=40, description="Pin its Bulk360 SMS to one account")


class ClientEdit(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    webhook_url: HttpUrl | None = None
    clear_webhook: bool = False
    device_ids: list[str] | None = Field(None, max_length=20)
    receive_inbound: bool | None = None
    sender_name: str | None = Field(None, max_length=40)
    brand_name: str | None = Field(None, max_length=40, description="Empty string: none")
    daily_limit: int | None = Field(None, ge=0, le=1_000_000, description="0 = no limit")
    active: bool | None = None
    route: Literal["phones", "bulk360", "fallback"] | None = None
    bulk360_account_id: str | None = Field(None, max_length=40, description="Empty string: any account, in order")


def _client_out(db: Session, c: ApiClient) -> dict:
    return {"id": c.id, "name": c.name, "key_prefix": c.key_prefix, "webhook_url": c.webhook_url,
            "device_ids": c.device_ids or [], "receive_inbound": c.receive_inbound, "sender_name": c.sender_name,
            "brand_name": c.brand_name,
            "daily_limit": c.daily_limit, "sent_today": service.sent_today(db, c.id), "active": c.active,
            "route": c.route or "phones", "bulk360_account_id": c.bulk360_account_id,
            "created_by": c.created_by, "created_at": iso(c.created_at)}


def _check_devices(db: Session, ids: list[str]) -> list[str]:
    out = []
    for i in ids:
        if db.get(Device, i) is None:
            raise HTTPException(422, f"device_ids: no phone {i}")
        if i not in out:
            out.append(i)
    return out


def _check_brand(raw: str | None) -> str | None:
    try:
        return phones.clean_brand(raw)
    except ValueError as exc:
        raise HTTPException(422, f"brand_name: {exc}") from exc


def _check_route(route: str) -> str:
    if route == "bulk360" and not bulk360.enabled():
        raise HTTPException(422, "route: no Bulk360 account is set up (console → Bulk360)")
    return route


def _check_b360_account(db: Session, acct_id: str | None) -> str | None:
    if not acct_id:
        return None
    if acct_id not in {a.id for a in bulk360.accounts(db, enabled_only=False)}:
        raise HTTPException(422, "bulk360_account_id: no such Bulk360 account")
    return acct_id


@router.get("/clients")
def clients(db: Session = Depends(get_db), ctx: Ctx = Depends(need("clients.view"))):
    q = select(ApiClient).order_by(ApiClient.created_at)
    ids = _own_client_ids(db, ctx)
    if ids is not None:
        q = q.where(ApiClient.id.in_(ids or {""}))
    return {"clients": [_client_out(db, c) for c in db.scalars(q)]}


@router.post("/clients", status_code=201)
def create_client(body: ClientIn, db: Session = Depends(get_db), ctx: Ctx = Depends(need("clients.manage"))):
    key = new_api_key()
    secret = "whsec_" + secrets.token_urlsafe(32) if body.webhook_url else None
    c = ApiClient(id=crypto.new_id("app"), name=body.name.strip(), key_hash=crypto.sha256_hex(key),
                  key_prefix=key[:10], webhook_url=str(body.webhook_url) if body.webhook_url else None,
                  webhook_secret=secret, device_ids=_check_devices(db, body.device_ids),
                  receive_inbound=body.receive_inbound, sender_name=(body.sender_name or "").strip() or None,
                  brand_name=_check_brand(body.brand_name), daily_limit=body.daily_limit,
                  route=_check_route(body.route),
                  bulk360_account_id=_check_b360_account(db, body.bulk360_account_id), created_by=ctx.owner_tag)
    db.add(c)
    audit(db, ctx.actor, "client.created", c.id, c.name)
    db.flush()
    # The API key and webhook secret are shown exactly once.
    return _client_out(db, c) | {"api_key": key, "webhook_secret": secret}


@router.patch("/clients/{client_id}")
def edit_client(client_id: str, body: ClientEdit, db: Session = Depends(get_db),
                ctx: Ctx = Depends(need("clients.manage"))):
    c = _client_for(db, ctx, client_id)
    secret = None
    if body.name is not None:
        c.name = body.name.strip()
    if body.clear_webhook:
        c.webhook_url, c.webhook_secret = None, None
    elif body.webhook_url is not None:
        c.webhook_url = str(body.webhook_url)
        if not c.webhook_secret:
            secret = c.webhook_secret = "whsec_" + secrets.token_urlsafe(32)
    if body.device_ids is not None:
        c.device_ids = _check_devices(db, body.device_ids)
    if body.receive_inbound is not None:
        c.receive_inbound = body.receive_inbound
    if body.sender_name is not None:
        c.sender_name = body.sender_name.strip() or None
    if body.brand_name is not None:
        c.brand_name = _check_brand(body.brand_name)
    if body.daily_limit is not None:
        c.daily_limit = body.daily_limit or None
    if body.active is not None:
        c.active = body.active
    if body.route is not None:
        c.route = _check_route(body.route)
    if body.bulk360_account_id is not None:
        c.bulk360_account_id = _check_b360_account(db, body.bulk360_account_id)
    audit(db, ctx.actor, "client.edited", c.id, body.model_dump_json(exclude_none=True, exclude={"webhook_url"}))
    return _client_out(db, c) | ({"webhook_secret": secret} if secret else {})


@router.post("/clients/{client_id}/rotate-key")
def rotate_key(client_id: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("clients.manage"))):
    """A new API key; the old one stops working at once."""
    c = _client_for(db, ctx, client_id)
    key = new_api_key()
    c.key_hash, c.key_prefix = crypto.sha256_hex(key), key[:10]
    audit(db, ctx.actor, "client.key_rotated", c.id)
    return _client_out(db, c) | {"api_key": key}


@router.post("/clients/{client_id}/rotate-webhook-secret")
def rotate_secret(client_id: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("clients.manage"))):
    c = _client_for(db, ctx, client_id)
    if not c.webhook_url:
        raise HTTPException(409, "this app has no webhook")
    c.webhook_secret = "whsec_" + secrets.token_urlsafe(32)
    audit(db, ctx.actor, "client.webhook_secret_rotated", c.id)
    return _client_out(db, c) | {"webhook_secret": c.webhook_secret}


@router.delete("/clients/{client_id}", status_code=204)
def delete_client(client_id: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("clients.manage"))):
    """Deletes the app and cancels what it still has queued; its sent log stays, unlinked."""
    c = _client_for(db, ctx, client_id)
    for m in db.scalars(select(Message).where(Message.client_id == c.id, Message.status == "queued")):
        m.status, m.finished_at, m.error = "cancelled", utcnow(), "app deleted"
    audit(db, ctx.actor, "client.deleted", c.id, c.name)
    db.delete(c)


# --- messages -----------------------------------------------------------------------------------
@router.get("/messages")
def messages(status: str | None = None, client_id: str | None = None, q: str | None = None, limit: int = 100,
             offset: int = 0, db: Session = Depends(get_db), ctx: Ctx = Depends(need("messages.view"))):
    query = select(Message)
    ids = _own_client_ids(db, ctx)
    if ids is not None:
        query = query.where(or_(Message.client_id.in_(ids or {""}), Message.created_by == ctx.actor))
    if status:
        query = query.where(Message.status == status)
    if client_id:
        query = query.where(Message.client_id == client_id)
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(Message.to_phone.like(like), Message.external_ref.like(like), Message.id == q.strip()))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(Message.created_at.desc()).offset(max(offset, 0)).limit(max(1, min(limit, 500))))
    names = dict(db.execute(select(ApiClient.id, ApiClient.name)).all())
    labels = dict(db.execute(select(Device.id, Device.label)).all())
    out = []
    for m in rows:
        row = message_out(m, with_body=ctx.can("messages.body"))
        if row.get("body") and m.channel == "otp" and ctx.role != "owner":
            row["body"] = re.sub(r"\d", "•", row["body"])  # sign-in codes: only owners see the digits
        row["app"] = names.get(m.client_id) if m.client_id else "console"
        row["device"] = labels.get(m.device_id) if m.device_id else None
        if not ctx.can("messages.body"):
            row["to"] = phones.mask(m.to_phone) if not ctx.can("messages.manage") else m.to_phone
        out.append(row)
    return {"total": total, "messages": out}


class ConsoleSend(BaseModel):
    to: str = Field(max_length=40)
    body: str = Field(max_length=1600)
    device_id: str | None = Field(None, max_length=40)
    client_id: str | None = Field(None, max_length=40, description="Send as this app (its phones and limit)")
    route: Literal["phones", "bulk360", "fallback"] | None = None
    brand_name: str | None = Field(None, max_length=40, description="Without an app: the brand after RM0")


@router.post("/messages", status_code=202)
def console_send(body: ConsoleSend, db: Session = Depends(get_db), ctx: Ctx = Depends(need("messages.send"))):
    client = _client_for(db, ctx, body.client_id) if body.client_id else None
    try:
        m = service.enqueue(db, client=client, actor=ctx.actor, to=body.to, body=body.body, channel="console",
                            device_id=body.device_id, priority=1, route=body.route,
                            brand=None if client else _check_brand(body.brand_name))
    except service.QueueError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    audit(db, ctx.actor, "message.sent_from_console", m.id, phones.mask(m.to_phone))
    db.flush()
    return message_out(m)


@router.post("/messages/{message_id}/cancel")
def cancel(message_id: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("messages.manage"))):
    m = _message_for(db, ctx, message_id)
    if not service.cancel(db, m, ctx.actor):
        raise HTTPException(409, f"already {m.status}")
    return message_out(m)


@router.post("/messages/{message_id}/retry")
def retry(message_id: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("messages.manage"))):
    m = _message_for(db, ctx, message_id)
    if not service.retry(db, m, ctx.actor):
        raise HTTPException(409, "only a failed or expired message whose text is still kept can be retried")
    return message_out(m)


# --- inbox ----------------------------------------------------------------------------------------
@router.get("/inbox")
def inbox(limit: int = 100, offset: int = 0, db: Session = Depends(get_db), ctx: Ctx = Depends(need("inbox.view"))):
    labels = dict(db.execute(select(Device.id, Device.label)).all())
    rows = db.scalars(select(Inbound).order_by(Inbound.created_at.desc()).offset(max(offset, 0))
                      .limit(max(1, min(limit, 500))))
    out = []
    for i in rows:
        row = inbound_out(i) | {"device": labels.get(i.device_id)}
        if not ctx.can("messages.body"):
            row["body"] = None
        out.append(row)
    return {"messages": out}


# --- console users ------------------------------------------------------------------------------
class UserIn(BaseModel):
    username: str = Field(min_length=2, max_length=60, pattern=r"^[A-Za-z0-9._-]+$")
    password: str = Field(min_length=10, max_length=200)
    role: str = "operator"


class UserEdit(BaseModel):
    role: str | None = None
    password: str | None = Field(None, min_length=10, max_length=200)


@router.get("/roles")
def roles(_: str = Depends(require_admin)):
    return {"roles": {k: {"label": v["label"], "permissions": sorted(v["perms"]), "scope": v["scope"]}
                      for k, v in ROLES.items()}, "permissions": PERMISSIONS}


@router.get("/users")
def users(db: Session = Depends(get_db), _: Ctx = Depends(need("admins.manage"))):
    return {"users": [{"username": u.username, "role": u.role, "created_at": iso(u.created_at),
                       "last_login_at": iso(u.last_login_at)}
                      for u in db.scalars(select(AdminUser).order_by(AdminUser.created_at))]}


@router.post("/users", status_code=201)
def create_user(body: UserIn, db: Session = Depends(get_db), ctx: Ctx = Depends(need("admins.manage"))):
    name = body.username.strip().lower()
    if body.role not in ROLES:
        raise HTTPException(422, f"role must be one of {', '.join(ROLES)}")
    if db.get(AdminUser, name) is not None:
        raise HTTPException(409, "that username is taken")
    db.add(AdminUser(username=name, password_hash=hash_password(body.password), role=body.role))
    audit(db, ctx.actor, "admin.user_created", detail=f"{name} as {body.role}")
    return {"username": name, "role": body.role}


def _owners_left(db: Session, without: str) -> int:
    return db.scalar(select(func.count()).select_from(AdminUser)
                     .where(AdminUser.role == "owner", AdminUser.username != without)) or 0


@router.patch("/users/{username}")
def edit_user(username: str, body: UserEdit, db: Session = Depends(get_db),
              ctx: Ctx = Depends(need("admins.manage"))):
    u = db.get(AdminUser, username.lower())
    if u is None:
        raise HTTPException(404, "no such user")
    if body.role is not None:
        if body.role not in ROLES:
            raise HTTPException(422, f"role must be one of {', '.join(ROLES)}")
        if u.role == "owner" and body.role != "owner" and not _owners_left(db, u.username):
            raise HTTPException(409, "keep at least one owner")
        u.role = body.role
    if body.password is not None:
        u.password_hash = hash_password(body.password)
    audit(db, ctx.actor, "admin.user_edited", detail=f"{u.username}: role {u.role}"
          + (", password reset" if body.password else ""))
    return {"username": u.username, "role": u.role}


@router.delete("/users/{username}", status_code=204)
def delete_user(username: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("admins.manage"))):
    u = db.get(AdminUser, username.lower())
    if u is None:
        raise HTTPException(404, "no such user")
    if u.role == "owner" and not _owners_left(db, u.username):
        raise HTTPException(409, "keep at least one owner")
    audit(db, ctx.actor, "admin.user_deleted", detail=u.username)
    db.delete(u)


# --- audit ------------------------------------------------------------------------------------------
@router.get("/audit")
def audit_log(limit: int = 200, db: Session = Depends(get_db), _: Ctx = Depends(need("audit.view"))):
    rows = db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(max(1, min(limit, 1000))))
    return {"chain": verify_audit_chain(db),
            "entries": [{"id": a.id, "at": iso(a.at), "actor": a.actor, "action": a.action, "target": a.target,
                         "detail": a.detail} for a in rows]}


# --- version, one-tap update, change log (as get.ekyc) -------------------------------------
@router.get("/system")
def system_status(_: Ctx = Depends(need("system.update"))):
    from .. import system
    try:
        return system.check()
    except system.UpdateError as exc:
        return {**system.version(), "updatable": False, "reason": str(exc)[:300], "waiting": []}


@router.post("/system/update")
def system_update(db: Session = Depends(get_db), ctx: Ctx = Depends(need("system.update"))):
    from .. import system
    try:
        out = system.update()
    except system.UpdateError as exc:
        system.record({"status": "failed", "how": "console", "by": ctx.username or "token",
                       "from": system.version().get("commit"), "to": None, "error": str(exc)[:1000], "changes": []})
        audit(None, ctx.actor, "system.update_failed", detail=str(exc)[:300])
        raise HTTPException(409, str(exc)) from exc
    system.record({"status": "updated", "how": "console", "by": ctx.username or "token",
                   "from": out["from"], "to": out["to"], "changes": out["applied"], "steps": out["steps"]})
    audit(db, ctx.actor, "system.updated", detail=f"{out['from']} -> {out['to']}")
    system.restart_soon()
    return {**out, "restarting": True}


@router.get("/changelog")
def change_log(_: str = Depends(require_admin)):
    """Every signed-in user may read what changed; only owners update."""
    from .. import system
    return {"current": system.version(), "entries": system.changelog()}


# --- the Gateway app phones download (/app) ---------------------------------------------------
def _apk_out() -> dict:
    from .. import apk
    base = service.get_settings().public_url.rstrip("/")
    return {"apk": apk.info(), "page_url": f"{base}/app", "apk_url": f"{base}/app/{apk.FILENAME}",
            "source_url": service.get_settings().apk_source_url or None}


@router.get("/apk")
def apk_status(_: Ctx = Depends(need("devices.view"))):
    return _apk_out()


@router.put("/apk")
async def apk_upload(request: Request, ctx: Ctx = Depends(need("system.update"))):
    """The APK file as the request body. Owners only: every gateway phone installs what is here."""
    from .. import apk
    try:
        a = await apk.save_upload(request.stream(), ctx.username or "token")
    except apk.ApkError as exc:
        raise HTTPException(422, str(exc)) from exc
    audit(None, ctx.actor, "apk.uploaded", detail=f"{a['size']} bytes, sha256 {a['sha256'][:16]}")
    return _apk_out()


@router.post("/apk/fetch")
def apk_fetch(ctx: Ctx = Depends(need("system.update"))):
    from .. import apk
    try:
        a = apk.fetch(ctx.username or "token")
    except apk.ApkError as exc:
        raise HTTPException(409, str(exc)) from exc
    audit(None, ctx.actor, "apk.fetched", detail=f"{a['size']} bytes, sha256 {a['sha256'][:16]}")
    return _apk_out()


@router.delete("/apk", status_code=204)
def apk_delete(ctx: Ctx = Depends(need("system.update"))):
    from .. import apk
    apk.remove()
    audit(None, ctx.actor, "apk.removed")


# --- Changelog → Gateway app: is the APK up to date with the app code; build a new one ----------
@router.get("/apk/build")
def apk_build_status(_: str = Depends(require_admin)):
    from .. import apkbuild
    try:
        return apkbuild.status()
    except Exception as exc:  # noqa: BLE001 - git trouble must not break the page
        return {"needs_build": None, "reason": str(exc)[:300], "changes": [], "build": None}


@router.post("/apk/build")
def apk_build_start(ctx: Ctx = Depends(need("system.update"))):
    from .. import apkbuild
    try:
        st = apkbuild.start(ctx.username or "token")
    except apkbuild.BuildError as exc:
        raise HTTPException(409, str(exc)) from exc
    audit(None, ctx.actor, "apk.build_started")
    return st


# --- OTP by SMS request: per-app settings (the app can switch them too, PATCH /v1/sms-otp) ---------
@router.get("/clients/{client_id}/sms-otp")
def client_sms_otp(client_id: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("clients.view"))):
    from .. import smsotp
    return smsotp.view(db, _client_for(db, ctx, client_id))


@router.patch("/clients/{client_id}/sms-otp")
def client_sms_otp_change(client_id: str, body: dict, db: Session = Depends(get_db),
                          ctx: Ctx = Depends(need("clients.manage"))):
    from .. import smsotp
    c = _client_for(db, ctx, client_id)
    try:
        return smsotp.update(db, c, smsotp.clean(db, body), ctx.actor)
    except (smsotp.SmsOtpError, ValueError, TypeError) as exc:
        raise HTTPException(getattr(exc, "status", 422), str(exc)) from exc


# --- Bulk360 --------------------------------------------------------------------------------------
@router.get("/bulk360")
def bulk360_status(ctx: Ctx = Depends(need("overview.view"))):
    """Whether the paid route is set up, its accounts (never their secrets), balances and errors.
    Those who manage Bulk360 also get the delivery-report address (it holds a secret)."""
    out = bulk360.status()
    tok = bulk360.dn_token()
    base = service.get_settings().public_url.rstrip("/")
    if ctx.can("bulk360.manage") and tok:
        out["delivery_report_url"] = f"{base}/bulk360/dn/{tok}"
    mo = bulk360.mo_token()
    if ctx.can("bulk360.manage") and mo:
        out["incoming_url"] = f"{base}/bulk360/mo/{mo}"
    out["can_manage"] = ctx.can("bulk360.manage")
    return out


class Bulk360AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    app_key: str = Field(min_length=4, max_length=120, description="APP_KEY from Bulk360's HTTP API")
    app_secret: str = Field(min_length=4, max_length=200, description="APP_SECRET; never shown again")
    enabled: bool = True


class Bulk360AccountEdit(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=80)
    app_key: str | None = Field(None, min_length=4, max_length=120)
    app_secret: str | None = Field(None, min_length=4, max_length=200, description="Only to replace it")
    enabled: bool | None = None


def _b360_row(db: Session, acct_id: str):  # noqa: ANN202
    from ..db import Bulk360Account
    if acct_id == bulk360.ENV_ID:
        raise HTTPException(409, "the .env account is changed in .env (SMS_BULK360_KEY / SMS_BULK360_SECRET)")
    row = db.get(Bulk360Account, acct_id)
    if row is None:
        raise HTTPException(404, "no such Bulk360 account")
    return row


def _b360_out(db: Session, acct_id: str) -> dict:
    return next(bulk360.account_view(a) for a in bulk360.accounts(db, enabled_only=False) if a.id == acct_id)


@router.post("/bulk360/accounts", status_code=201)
def bulk360_add(body: Bulk360AccountIn, db: Session = Depends(get_db), ctx: Ctx = Depends(need("bulk360.manage"))):
    from ..db import Bulk360Account
    key = body.app_key.strip()
    if any(a.key == key for a in bulk360.accounts(db, enabled_only=False) if a.source != ".env"):
        raise HTTPException(409, "app_key: this Bulk360 account is already added")
    last = db.scalar(select(func.max(Bulk360Account.position))) or 0
    row = Bulk360Account(id=crypto.new_id("b360"), name=body.name.strip(), app_key=key,
                         app_secret=body.app_secret.strip(), enabled=body.enabled, position=last + 1,
                         created_by=ctx.actor)
    db.add(row)
    db.flush()
    audit(db, ctx.actor, "bulk360.account_added", row.id, f"{row.name} ({key[:6]}…)")
    return _b360_out(db, row.id)


@router.patch("/bulk360/accounts/{acct_id}")
def bulk360_edit(acct_id: str, body: Bulk360AccountEdit, db: Session = Depends(get_db),
                 ctx: Ctx = Depends(need("bulk360.manage"))):
    row = _b360_row(db, acct_id)
    changed = []
    if body.name is not None:
        row.name = body.name.strip()
        changed.append("name")
    if body.app_key is not None:
        row.app_key = body.app_key.strip()
        changed.append("key")
    if body.app_secret is not None:
        row.app_secret = body.app_secret.strip()
        changed.append("secret")
    if body.enabled is not None:
        row.enabled = body.enabled
        changed.append("enabled" if body.enabled else "disabled")
        bulk360.wake()
    audit(db, ctx.actor, "bulk360.account_edited", row.id, ", ".join(changed))
    db.flush()
    return _b360_out(db, row.id)


@router.delete("/bulk360/accounts/{acct_id}", status_code=204)
def bulk360_delete(acct_id: str, db: Session = Depends(get_db), ctx: Ctx = Depends(need("bulk360.manage"))):
    row = _b360_row(db, acct_id)
    for c in db.scalars(select(ApiClient).where(ApiClient.bulk360_account_id == acct_id)):
        c.bulk360_account_id = None  # its apps use any account again
    audit(db, ctx.actor, "bulk360.account_removed", row.id, row.name)
    db.delete(row)


class Bulk360Order(BaseModel):
    ids: list[str] = Field(max_length=50)


@router.post("/bulk360/order")
def bulk360_order(body: Bulk360Order, db: Session = Depends(get_db), ctx: Ctx = Depends(need("bulk360.manage"))):
    """The order accounts are tried in (the .env account, if any, always comes first)."""
    from ..db import Bulk360Account
    rows = {r.id: r for r in db.scalars(select(Bulk360Account))}
    ids = [i for i in body.ids if i in rows]
    for n, i in enumerate(ids + [i for i in rows if i not in ids], start=1):
        rows[i].position = n
    audit(db, ctx.actor, "bulk360.order_changed", detail=", ".join(rows[i].name for i in ids))
    db.flush()
    return bulk360.status()


@router.post("/bulk360/accounts/{acct_id}/balance")
def bulk360_account_balance(acct_id: str, db: Session = Depends(get_db), _: Ctx = Depends(need("clients.manage"))):
    acct = next((a for a in bulk360.accounts(db, enabled_only=False) if a.id == acct_id), None)
    if acct is None:
        raise HTTPException(404, "no such Bulk360 account")
    return bulk360.balance(acct)


@router.post("/bulk360/balance")
def bulk360_balance(db: Session = Depends(get_db), _: Ctx = Depends(need("clients.manage"))):
    """Every switched-on account's balance, asked now."""
    return {"accounts": [bulk360.balance(a) for a in bulk360.accounts(db)]}


@router.post("/bulk360/delivery-address")
def bulk360_new_delivery_address(db: Session = Depends(get_db), ctx: Ctx = Depends(need("bulk360.manage"))):
    """Makes (or replaces) the secret delivery-report address. Paste the new one into Bulk360."""
    from ..db import Setting
    if service.get_settings().bulk360_dn_token:
        raise HTTPException(409, "the address is set in .env (SMS_BULK360_DN_TOKEN); change it there")
    row = db.get(Setting, "bulk360_dn_token") or Setting(key="bulk360_dn_token")
    row.value = secrets.token_hex(24)
    db.add(row)
    audit(db, ctx.actor, "bulk360.delivery_address_changed")
    db.flush()
    return {"delivery_report_url": f"{service.get_settings().public_url.rstrip('/')}/bulk360/dn/{row.value}"}



@router.post("/bulk360/incoming-address")
def bulk360_new_incoming_address(db: Session = Depends(get_db), ctx: Ctx = Depends(need("bulk360.manage"))):
    """Makes (or replaces) the secret Incoming Message Hook address. Paste the new one into Bulk360."""
    from ..db import Setting
    if service.get_settings().bulk360_mo_token:
        raise HTTPException(409, "the address is set in .env (SMS_BULK360_MO_TOKEN); change it there")
    row = db.get(Setting, "bulk360_mo_token") or Setting(key="bulk360_mo_token")
    row.value = secrets.token_hex(24)
    db.add(row)
    audit(db, ctx.actor, "bulk360.incoming_address_changed")
    db.flush()
    return {"incoming_url": f"{service.get_settings().public_url.rstrip('/')}/bulk360/mo/{row.value}"}


class Bulk360Number(BaseModel):
    number: str = Field("", max_length=40, description="Bulk360's 2-way number users text; empty: none")


@router.put("/bulk360/incoming-number")
def bulk360_incoming_number(body: Bulk360Number, db: Session = Depends(get_db),
                            ctx: Ctx = Depends(need("bulk360.manage"))):
    from ..db import Setting
    num = body.number.strip()
    if num:
        try:
            num = phones.normalize(num, service.get_settings().default_country_code)
        except phones.BadNumber as exc:
            if not re.fullmatch(r"\d{4,8}", num):  # a short code is fine too
                raise HTTPException(422, f"number: {exc}") from exc
    row = db.get(Setting, "bulk360_mo_number") or Setting(key="bulk360_mo_number")
    row.value = num or None
    db.add(row)
    audit(db, ctx.actor, "bulk360.incoming_number_set", detail=num or "none")
    db.flush()
    return {"number": num}
