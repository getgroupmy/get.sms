"""The queue: what get.ride's migrations 0120 / 0190 do in SQL, done here.

- An app queues an SMS (enqueue). Phones that carry that app (its device list,
  or any phone when the list is empty) claim queued SMS, send them from the SIM
  and report each one. A failure goes back to the queue, for any phone, until it
  has been tried max_attempts times. A claim with no report for
  stale_sending_minutes is taken again (the phone died mid-send).
- A received SMS is filed and handed to the apps that take inbound SMS from
  that phone, by signed webhook.
- A phone pairs once with a 10-minute code from the console and keeps a device
  key of its own; only a hash of the key is stored.
"""
from __future__ import annotations

import logging
import secrets
import threading
from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from . import crypto, phones, webhooks
from .auth import GatewayRefused, new_device_key
from .config import get_settings
from .db import ApiClient, Device, Inbound, Message, Otp, Pairing, after_commit, audit, session_scope, utcnow

log = logging.getLogger("getsms.service")
_claim_lock = threading.Lock()  # one process: claims never hand the same SMS to two phones

FINAL = ("sent", "failed", "expired", "cancelled")
PAIR_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no look-alikes, as get.ride
CHANNEL_PRIORITY = {"otp": 0, "transactional": 3, "support": 3, "marketing": 8}
ROUTES = ("phones", "bulk360", "fallback")  # how an SMS leaves (app/bulk360.py has the paid route)


class QueueError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# --- devices --------------------------------------------------------------------------------
def is_online(d: Device, now: datetime | None = None) -> bool:
    if d.last_seen_at is None:
        return False
    return (now or utcnow()) - d.last_seen_at < timedelta(seconds=get_settings().offline_after_seconds)


def new_pairing_code(db: Session, actor: str, label: str | None) -> dict:
    raw = secrets.token_bytes(8)
    code = "".join(PAIR_ALPHABET[b % len(PAIR_ALPHABET)] for b in raw)
    expires = utcnow() + timedelta(minutes=get_settings().pair_code_minutes)
    # One live code per console user.
    db.execute(delete(Pairing).where(Pairing.created_by == actor, Pairing.used_at.is_(None)))
    db.add(Pairing(id=crypto.new_id("pair"), code_hash=crypto.sha256_hex(code), created_by=actor,
                   label=(label or "").strip()[:80] or None, expires_at=expires))
    audit(db, actor, "device.pair_code", detail=label)
    return {"code": f"{code[:4]}-{code[4:]}", "expires_at": expires.isoformat() + "Z"}


_pair_failures: list[datetime] = []


def pair(db: Session, code: str, install_id: str, label: str | None, sim_number: str | None,
         app_version: str | None) -> dict:
    now = utcnow()
    _pair_failures[:] = [t for t in _pair_failures if now - t < timedelta(minutes=10)]
    if len(_pair_failures) >= 20:
        raise GatewayRefused("GATEWAY_PAIR_BUSY", "Too many wrong codes. Wait 10 minutes and try again.", 429)
    install_id = (install_id or "").strip()[:200]
    if not install_id:
        raise GatewayRefused("GATEWAY_PAIR_DEVICE", "This phone sent no install id. Reinstall the app.", 400)
    clean = "".join(ch for ch in (code or "").upper() if ch.isalnum())
    p = db.scalar(select(Pairing).where(Pairing.code_hash == crypto.sha256_hex(clean), Pairing.used_at.is_(None),
                                        Pairing.expires_at > now))
    if p is None:
        _pair_failures.append(now)
        audit(None, "system", "device.pair_failed")
        raise GatewayRefused("GATEWAY_PAIR_CODE",
                             "That code is wrong or has expired. Make a new one in the get.sms console → Phones.", 400)
    key = new_device_key()
    # The same install pairing again keeps its row (and history), with a new key.
    d = db.scalar(select(Device).where(Device.install_id == install_id))
    if d is None:
        d = Device(id=crypto.new_id("dev"), install_id=install_id, key_hash=crypto.sha256_hex(key))
        db.add(d)
    d.key_hash = crypto.sha256_hex(key)
    if p.label:  # named on the pairing code: the console's name
        d.label, d.label_from_console = p.label, True
    elif not d.label_from_console:
        d.label = (label or "").strip()[:80] or d.label or "Gateway phone"
    d.sim_number = (sim_number or "").strip()[:32] or d.sim_number
    d.app_version = (app_version or "").strip()[:40] or None
    d.paired_by = p.created_by
    d.last_seen_at = now
    p.used_at = now
    p.device_id = d.id
    audit(db, p.created_by, "device.paired", d.id, d.label)
    return {"key": key, "device": d.id, "label": d.label}


def update_state(d: Device) -> str:
    """up_to_date, available, requested, or needs_reinstall: the APK on /app is newer but signed with
    another key than this phone's app, so Android will not install it over it."""
    from . import apk
    a = apk.info()
    if not a or not a.get("version_code") or not a.get("sha256"):
        return "up_to_date"
    if d.app_build is not None and d.app_build >= a["version_code"]:
        return "up_to_date"
    if (a.get("cert_sha256") and d.app_cert and a["cert_sha256"] != d.app_cert) or \
            d.update_refused_code == a["version_code"]:
        return "needs_reinstall"
    return "requested" if d.update_requested else "available"


def app_update_for(d: Device) -> dict | None:
    """The newer Gateway app this phone should install, if any (the APK on /app)."""
    from . import apk
    if update_state(d) not in ("available", "requested"):
        return None
    a = apk.info() or {}
    s = get_settings()
    return {"version_code": a["version_code"], "version_name": a.get("version_name"),
            "url": f"{s.public_url.rstrip('/')}/app/{apk.FILENAME}", "sha256": a["sha256"], "size": a.get("size"),
            "install": "now" if d.update_requested else ("auto" if s.app_auto_update else "manual")}


def heartbeat(db: Session, d: Device, label: str | None, sim_number: str | None, app_version: str | None,
              app_build: int | None = None, app_cert: str | None = None,
              update_refused: int | None = None) -> dict:
    d.last_seen_at = utcnow()
    if app_cert and len(app_cert) == 64:
        d.app_cert = app_cert.lower()
    if update_refused and update_refused != d.update_refused_code:
        d.update_refused_code = update_refused
        audit(db, "system", "device.update_refused", d.id, f"build {update_refused}: signed with another key")
    if app_build is not None and app_build > 0:
        if d.app_build is not None and app_build > d.app_build:
            audit(db, "system", "device.app_updated", d.id, f"build {d.app_build} -> {app_build}")
        d.app_build = app_build
    # The name typed in the app, unless the phone was named in the console.
    if label and label.strip() and not d.label_from_console:
        d.label = label.strip()[:80]
    if sim_number and sim_number.strip():
        d.sim_number = sim_number.strip()[:32]
    if app_version:
        d.app_version = app_version.strip()[:40]
    update = app_update_for(d)
    if update is None and update_state(d) != "needs_reinstall":
        d.update_requested = False  # up to date: a console request is done
    return {"id": d.id, "label": d.label, "enabled": d.enabled, "poll_max_seconds": get_settings().poll_max_seconds,
            "update": update}


# --- sending ----------------------------------------------------------------------------------
def sent_today(db: Session, client_id: str) -> int:
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    return db.scalar(select(func.count()).select_from(Message)
                     .where(Message.client_id == client_id, Message.created_at >= start)) or 0


def enqueue(db: Session, *, client: ApiClient | None, actor: str, to: str, body: str, channel: str = "transactional",
            external_ref: str | None = None, ttl_minutes: int | None = None, device_id: str | None = None,
            priority: int | None = None, route: str | None = None, brand: str | None = None) -> Message:
    s = get_settings()
    try:
        number = phones.normalize(to, s.default_country_code)
    except phones.BadNumber as exc:
        raise QueueError(422, f"to: {exc}") from exc
    body = (body or "").replace("\r\n", "\n")
    if not body.strip():
        raise QueueError(422, "body: empty")
    if len(body) > 1600:
        raise QueueError(422, "body: at most 1600 characters")
    channel = (channel or "transactional").strip().lower()[:30]
    if client is not None and client.daily_limit is not None and sent_today(db, client.id) >= client.daily_limit:
        raise QueueError(429, f"daily limit of {client.daily_limit} SMS reached for this app")
    if device_id is not None:
        d = db.get(Device, device_id)
        allowed = client is None or not client.device_ids or device_id in client.device_ids
        if d is None or not allowed:
            raise QueueError(422, "device_id: not a phone this app may use")
    if route is not None and route not in ROUTES:
        raise QueueError(422, "route: phones, bulk360 or fallback")
    # A chosen phone means that phone; otherwise the message's route, else the app's.
    route = "phones" if device_id is not None else (route or (client.route if client else None) or "phones")
    from . import bulk360
    if route == "bulk360" and not bulk360.enabled():
        raise QueueError(503, "route: Bulk360 is not set up on this server (SMS_BULK360_KEY and SMS_BULK360_SECRET)")
    # Phones send "RM0 <brand>: <text>" to Malaysian numbers (Bulk360 adds its own), so an app needs a brand.
    brand = brand or (client.brand_name if client is not None else None)
    if route != "bulk360" and phones.needs_brand(number) and not brand:
        raise QueueError(422, ("this app has no brand name: SMS from the phones to Malaysian numbers must start "
                               "with RM0 and the brand (console: Apps → Edit → Brand name)") if client is not None
                         else "brand_name: SMS from the phones to Malaysian numbers start with RM0 and a brand name")
    ttl = ttl_minutes if ttl_minutes and ttl_minutes > 0 else s.default_ttl_minutes
    now = utcnow()
    m = Message(id=crypto.new_id("msg"), client=client, client_id=client.id if client else None,
                external_ref=(external_ref or None) and external_ref[:200], channel=channel,
                priority=priority if priority is not None else CHANNEL_PRIORITY.get(channel, 5),
                to_phone=number, body=body, status="queued",
                segments=phones.segments(body if route == "bulk360" else phones.branded(number, brand, body)),
                pin_device_id=device_id, route=route, brand=brand, created_by=actor, created_at=now,
                expires_at=now + timedelta(minutes=min(ttl, 7 * 24 * 60)))
    db.add(m)
    if route == "bulk360":
        from . import bulk360
        after_commit(db, bulk360.wake)  # no 3 s wait for an OTP
    return m


def phone_text(m: Message) -> str:
    """The text a phone sends: with "RM0 <brand>: " in front for Malaysian numbers."""
    return phones.branded(m.to_phone, m.brand, m.body or "")


def claim(db: Session, d: Device, limit: int | None = None) -> list[Message]:
    """The next SMS for this phone, marked as sending (get.ride's gateway_claim_sms)."""
    s = get_settings()
    d.last_seen_at = utcnow()
    if not d.enabled:
        return []
    limit = max(1, min(limit or s.claim_limit, 50))
    now = utcnow()
    stale = now - timedelta(minutes=s.stale_sending_minutes)
    with _claim_lock:
        candidates = db.scalars(
            select(Message)
            .where(Message.attempts < s.max_attempts, Message.expires_at > now, Message.route != "bulk360",
                   or_(Message.status == "queued",
                       (Message.status == "sending") & (Message.claimed_at < stale)))
            .order_by(Message.priority, Message.created_at)
            .limit(500)).all()
        picked: list[Message] = []
        for m in candidates:
            if m.pin_device_id and m.pin_device_id != d.id:
                continue
            ids = (m.client.device_ids if m.client else None) or []
            if ids and d.id not in ids:
                continue
            m.status, m.device_id, m.claimed_at, m.provider = "sending", d.id, now, "phone"
            m.attempts += 1
            picked.append(m)
            if len(picked) >= limit:
                break
        db.flush()
    return picked


def report(db: Session, d: Device, message_id: str, ok: bool, error: str | None) -> Message | None:
    """How a claimed SMS went (get.ride's gateway_report_sms)."""
    m = db.get(Message, message_id)
    if m is None or m.device_id != d.id or m.status != "sending":
        return None  # a late or repeated report: nothing to do
    now = utcnow()
    d.last_seen_at = now
    if ok:
        m.status, m.sent_at, m.finished_at, m.error = "sent", now, now, None
        d.sent_count += 1
    else:
        d.failed_count += 1
        m.error = (error or "The phone could not send it.")[:500]
        if m.attempts >= get_settings().max_attempts:
            if to_bulk360(db, m):
                return m
            m.status, m.finished_at = "failed", now
        else:
            m.status, m.device_id, m.claimed_at = "queued", None, None  # any phone may try again
    if m.status in FINAL:
        webhooks.message_event(m)
        _otp_failed(db, m)
    return m


def to_bulk360(db: Session, m: Message) -> bool:
    """Route "fallback": hand an SMS the phones could not send to Bulk360 (if it is set up)."""
    from . import bulk360
    if m.route != "fallback" or m.pin_device_id or not bulk360.enabled():
        return False
    m.route, m.status, m.device_id, m.claimed_at = "bulk360", "queued", None, None
    after_commit(db, bulk360.wake)
    return True


def receive_external(db: Session, provider: str, sender: str, body: str, received_at: datetime | None,
                     to_number: str | None = None, ref: str | None = None) -> Inbound | None:
    """An SMS a provider's number received (Bulk360 2-way). None: already had it (same ref)."""
    ref = (ref or "").strip()[:80] or None
    if ref and db.scalar(select(Inbound.id).where(Inbound.provider == provider, Inbound.provider_ref == ref)):
        return None
    i = Inbound(id=crypto.new_id("in"), from_phone=(sender or "?").strip()[:32], body=(body or "")[:1600],
                received_at=received_at or utcnow(), provider=provider, provider_ref=ref,
                to_number=(to_number or "").strip()[:32] or None)
    db.add(i)
    db.flush()
    from . import smsotp
    if smsotp.handle(db, i, None) is None:
        webhooks.inbound_event(i, inbound_clients(db, provider))
    return i


def receive(db: Session, d: Device, sender: str, body: str, received_at: datetime | None) -> Inbound:
    """An SMS this phone received (get.ride's gateway_receive_sms)."""
    now = utcnow()
    d.last_seen_at = now
    d.received_count += 1
    i = Inbound(id=crypto.new_id("in"), device=d, device_id=d.id, from_phone=(sender or "?").strip()[:32],
                body=(body or "")[:1600], received_at=received_at or now)
    db.add(i)
    db.flush()
    from . import smsotp
    if smsotp.handle(db, i, d) is None:  # an OTP request is the app's (webhooks otp.*), not an ordinary SMS
        webhooks.inbound_event(i, inbound_clients(db, d.id))
    return i


def inbound_clients(db: Session, device_id: str) -> list[ApiClient]:
    """Apps that take received SMS from this phone, or (device_id "bulk360") from Bulk360's 2-way
    number: those that send through Bulk360 or use any phone."""
    clients = db.scalars(select(ApiClient).where(ApiClient.active.is_(True), ApiClient.receive_inbound.is_(True)))
    if device_id == "bulk360":
        return [c for c in clients if not c.device_ids or c.route in ("bulk360", "fallback")]
    return [c for c in clients if not c.device_ids or device_id in c.device_ids]


def cancel(db: Session, m: Message, actor: str) -> bool:
    if m.status != "queued":
        return False
    m.status, m.finished_at, m.error = "cancelled", utcnow(), "cancelled by " + actor
    audit(db, actor, "message.cancelled", m.id)
    webhooks.message_event(m)
    return True


def retry(db: Session, m: Message, actor: str) -> bool:
    if m.status not in ("failed", "expired") or m.body is None:
        return False
    now = utcnow()
    m.status, m.device_id, m.claimed_at, m.finished_at, m.error, m.attempts = "queued", None, None, None, None, 0
    m.provider = m.provider_ref = m.delivery = m.delivery_error = m.delivered_at = m.operator = None
    m.expires_at = now + timedelta(minutes=get_settings().default_ttl_minutes)
    audit(db, actor, "message.retried", m.id)
    if m.route == "bulk360":
        from . import bulk360
        after_commit(db, bulk360.wake)
    return True


# --- OTP ----------------------------------------------------------------------------------------
DEFAULT_OTP_TEMPLATE = "Your {app} code is {code}. It expires in {minutes} minutes. Do not share it."


def otp_send(db: Session, client: ApiClient, to: str, *, length: int = 6, ttl_seconds: int | None = None,
             template: str | None = None, external_ref: str | None = None) -> tuple[Otp, Message]:
    s = get_settings()
    try:
        number = phones.normalize(to, s.default_country_code)
    except phones.BadNumber as exc:
        raise QueueError(422, f"to: {exc}") from exc
    length = max(4, min(length, 8))
    ttl = max(60, min(ttl_seconds or s.otp_ttl_seconds, 3600))
    now = utcnow()
    last = db.scalar(select(Otp.created_at).where(Otp.client_id == client.id, Otp.to_phone == number)
                     .order_by(Otp.created_at.desc()).limit(1))
    if last is not None and now - last < timedelta(seconds=s.otp_resend_seconds):
        wait = s.otp_resend_seconds - int((now - last).total_seconds())
        raise QueueError(429, f"a code was just sent to this number; try again in {wait} s")
    template = template or DEFAULT_OTP_TEMPLATE
    if "{code}" not in template:
        raise QueueError(422, "template: must contain {code}")
    code = "".join(secrets.choice("0123456789") for _ in range(length))
    text = (template.replace("{app}", client.sender_name or client.name)
            .replace("{minutes}", str(max(1, ttl // 60))).replace("{code}", code))
    # An OTP that has not left by the time it expires is useless: it expires with it.
    m = enqueue(db, client=client, actor=f"client:{client.id}", to=number, body=text, channel="otp",
                external_ref=external_ref, ttl_minutes=max(1, ttl // 60))
    # Older live codes for this number stop working: only the newest one counts.
    db.execute(update(Otp).where(Otp.client_id == client.id, Otp.to_phone == number, Otp.verified_at.is_(None),
                                 Otp.expires_at > now).values(expires_at=now))
    o = Otp(id=crypto.new_id("otp"), client_id=client.id, to_phone=number,
            code_hash=crypto.keyed_hash(f"{client.id}|{number}|{code}"), message_id=m.id,
            expires_at=now + timedelta(seconds=ttl))
    db.add(o)
    return o, m


def otp_verify(db: Session, client: ApiClient, code: str, otp_id: str | None, to: str | None) -> dict:
    s = get_settings()
    now = utcnow()
    if otp_id:
        o = db.get(Otp, otp_id)
        if o is not None and o.client_id != client.id:
            o = None
    else:
        try:
            number = phones.normalize(to or "", s.default_country_code)
        except phones.BadNumber as exc:
            raise QueueError(422, f"to: {exc}") from exc
        o = db.scalar(select(Otp).where(Otp.client_id == client.id, Otp.to_phone == number,
                                        Otp.source != "sms_inbound")
                      .order_by(Otp.created_at.desc()).limit(1))
    if o is None:
        return {"valid": False, "reason": "not_found"}
    if o.source == "sms_inbound":  # nothing to type: the user texts the code (GET /v1/otp/{id})
        return {"valid": o.verified_at is not None, "reason": None if o.verified_at else "waiting_for_sms",
                "id": o.id, "to": o.to_phone or None}
    if o.verified_at is not None:
        return {"valid": False, "reason": "already_used", "id": o.id}
    if o.expires_at <= now:
        return {"valid": False, "reason": "expired", "id": o.id}
    if o.attempts >= s.otp_max_attempts:
        return {"valid": False, "reason": "too_many_attempts", "id": o.id}
    o.attempts += 1
    clean = "".join(ch for ch in (code or "") if ch.isdigit())
    if not secrets.compare_digest(crypto.keyed_hash(f"{client.id}|{o.to_phone}|{clean}"), o.code_hash):
        left = s.otp_max_attempts - o.attempts
        return {"valid": False, "reason": "wrong_code", "id": o.id, "attempts_left": left}
    o.verified_at = now
    return {"valid": True, "id": o.id, "to": o.to_phone}


def _otp_failed(db: Session, m: Message) -> None:
    if m.channel == "otp" and m.status != "sent":
        db.execute(update(Otp).where(Otp.message_id == m.id).values(expires_at=utcnow()))


# --- housekeeping --------------------------------------------------------------------------------
def housekeeping() -> dict:
    s = get_settings()
    now = utcnow()
    out = {"expired": 0, "erased": 0}
    with session_scope() as db:
        expired = db.scalars(select(Message).where(Message.status.in_(("queued", "sending")),
                                                   Message.expires_at <= now)).all()
        for m in expired:
            if m.status == "sending" and m.claimed_at and now - m.claimed_at < timedelta(
                    minutes=s.stale_sending_minutes):
                continue  # a phone has it right now: its report decides
            m.status, m.finished_at = "expired", now
            m.error = m.error or "No gateway phone sent it in time."
            webhooks.message_event(m)
            _otp_failed(db, m)
            out["expired"] += 1
        # A queued SMS that used up its tries without a final report.
        for m in db.scalars(select(Message).where(Message.status == "queued", Message.route != "bulk360",
                                                  Message.attempts >= s.max_attempts)).all():
            if to_bulk360(db, m):
                continue
            m.status, m.finished_at = "failed", now
            webhooks.message_event(m)
            _otp_failed(db, m)
        if s.retention_days > 0:
            cutoff = now - timedelta(days=s.retention_days)
            r1 = db.execute(update(Message).where(Message.finished_at < cutoff, Message.body.is_not(None))
                            .values(body=None))
            r2 = db.execute(update(Inbound).where(Inbound.created_at < cutoff, Inbound.body.is_not(None))
                            .values(body=None))
            out["erased"] = (r1.rowcount or 0) + (r2.rowcount or 0)
        db.execute(delete(Pairing).where(Pairing.expires_at < now - timedelta(days=1)))
        db.execute(delete(Otp).where(Otp.created_at < now - timedelta(days=2)))
    return out


def stats(db: Session, client_ids: set[str] | None = None) -> dict:
    """Counts for the dashboard; client_ids limits them to those apps (None = all)."""
    now = utcnow()
    since = now - timedelta(hours=24)

    def scoped(q):  # noqa: ANN001, ANN202
        return q if client_ids is None else q.where(Message.client_id.in_(client_ids or {""}))

    by_status = dict(db.execute(scoped(select(Message.status, func.count()).where(Message.created_at >= since)
                                       .group_by(Message.status))).all())
    queued = db.scalar(scoped(select(func.count()).select_from(Message).where(Message.status == "queued"))) or 0
    sending = db.scalar(scoped(select(func.count()).select_from(Message).where(Message.status == "sending"))) or 0
    oldest = db.scalar(scoped(select(func.min(Message.created_at)).where(Message.status == "queued")))
    received = db.scalar(select(func.count()).select_from(Inbound).where(Inbound.created_at >= since)) or 0
    devices = db.scalars(select(Device)).all()
    return {
        "last_24h": {k: by_status.get(k, 0) for k in ("queued", "sending", *FINAL)} | {"received": received},
        "queue": {"queued": queued, "sending": sending,
                  "oldest_wait_seconds": int((now - oldest).total_seconds()) if oldest else 0},
        "devices": {"total": len(devices), "online": sum(1 for d in devices if is_online(d, now)),
                    "enabled": sum(1 for d in devices if d.enabled)},
    }
