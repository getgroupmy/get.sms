"""OTP by SMS request: the user texts the app's number, instead of (only) the app texting the user.

Two variants, each switched on or off per app (and for the whole server by
SMS_OTP_BY_SMS):

- **Reply** (`reply_enabled`): the user texts the app's keyword (e.g. GETRIDE) to
  one of the app's phones. get.sms texts a one-time code back to that number,
  and the app checks what the user types with POST /v1/otp/verify. Webhook
  `otp.requested`.
- **Inbound** (`inbound_enabled`): the app starts a check (POST /v1/otp/inbound)
  and shows the user a code to text, e.g. "GETRIDE 482193", with an sms: link.
  Receiving it proves the user has that number; nothing is sent back, so it
  costs no SMS. Webhook `otp.verified`; or GET /v1/otp/{id}.

Either way the sender must be a phone number (not a short code or a name) whose
country calling code is in the app's list, and may ask at most
per_number_per_hour times an hour. A refused request gets no reply (no SMS to a
number outside the list, whatever is sent in), is recorded on the Inbox row, and
the app gets `otp.refused`.

The settings live here; an app reads them (GET /v1/sms-otp, e.g. to show the
number and keyword) and can switch the variants on and off (PATCH /v1/sms-otp).
Which phones receive the requests is set in the console.
"""
from __future__ import annotations

import re
import secrets
from datetime import timedelta
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import crypto, phones, webhooks
from .config import get_settings
from .db import ApiClient, Device, Inbound, Otp, audit, iso, utcnow

DEFAULTS: dict = {
    "reply_enabled": False,
    "inbound_enabled": False,
    "keyword": None,  # e.g. "GETRIDE": what the user texts; letters and digits, 2-20
    "device_ids": [],  # phones that receive the requests; empty: the app's phones (or any)
    "countries": [],  # calling codes allowed, digits only, e.g. ["60", "65"]; empty: nobody
    "reply_template": None,  # the reply's text; must contain {code}
    "per_number_per_hour": 3,
    "code_length": 6,
    "ttl_seconds": 300,
}
APP_EDITABLE = {"reply_enabled", "inbound_enabled", "keyword", "countries", "reply_template", "per_number_per_hour",
                "code_length", "ttl_seconds"}  # device_ids: console only (they are the server's phones)


class SmsOtpError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def config(c: ApiClient) -> dict:
    return DEFAULTS | (c.sms_otp or {})


def enabled_globally() -> bool:
    return get_settings().otp_by_sms


def clean(db: Session, patch: dict, allowed: set[str] | None = None) -> dict:
    """Checks a settings change; returns the cleaned fields. Raises SmsOtpError(422)."""
    out: dict = {}
    for k, v in patch.items():
        if v is None and k not in ("keyword", "reply_template"):
            continue
        if allowed is not None and k not in allowed:
            raise SmsOtpError(422, f"{k}: set in the get.sms console")
        if k not in DEFAULTS:
            raise SmsOtpError(422, f"{k}: unknown setting")
        if k in ("reply_enabled", "inbound_enabled"):
            out[k] = bool(v)
        elif k == "keyword":
            kw = (v or "").strip().upper()
            if kw and not re.fullmatch(r"[A-Z][A-Z0-9]{1,19}", kw):
                raise SmsOtpError(422, "keyword: 2-20 letters and digits, starting with a letter")
            out[k] = kw or None
        elif k == "countries":
            codes = []
            for x in v if isinstance(v, list) else []:
                d = re.sub(r"\D", "", str(x))
                if not 1 <= len(d) <= 4:
                    raise SmsOtpError(422, f"countries: {x!r} is not a calling code (e.g. 60)")
                if d not in codes:
                    codes.append(d)
            out[k] = codes
        elif k == "reply_template":
            t = (v or "").strip()
            if t and "{code}" not in t:
                raise SmsOtpError(422, "reply_template: must contain {code}")
            if len(t) > 300:
                raise SmsOtpError(422, "reply_template: at most 300 characters")
            out[k] = t or None
        elif k == "device_ids":
            ids = [str(x) for x in v] if isinstance(v, list) else []
            for i in ids:
                if i != BULK360 and db.get(Device, i) is None:
                    raise SmsOtpError(422, f"device_ids: no phone {i}")
            out[k] = list(dict.fromkeys(ids))
        elif k == "per_number_per_hour":
            out[k] = max(1, min(int(v), 20))
        elif k == "code_length":
            out[k] = max(4, min(int(v), 8))
        elif k == "ttl_seconds":
            out[k] = max(60, min(int(v), 3600))
    return out


def update(db: Session, c: ApiClient, changes: dict, actor: str) -> dict:
    cfg = config(c) | changes
    if (cfg["reply_enabled"] or cfg["inbound_enabled"]) and not cfg["keyword"]:
        raise SmsOtpError(422, "keyword: needed to switch OTP by SMS on")
    if (cfg["reply_enabled"] or cfg["inbound_enabled"]) and not cfg["countries"]:
        raise SmsOtpError(422, "countries: give at least one calling code (e.g. 60) to switch OTP by SMS on")
    if cfg["keyword"]:
        for other in db.scalars(select(ApiClient).where(ApiClient.id != c.id)):
            o = config(other)
            if o["keyword"] == cfg["keyword"] and set(_device_ids(db, other, o)) & set(_device_ids(db, c, cfg)):
                raise SmsOtpError(409, f"keyword: {cfg['keyword']} is already used by {other.name} on the same phone")
    c.sms_otp = {k: cfg[k] for k in DEFAULTS}
    audit(db, actor, "client.sms_otp_changed", c.id, ", ".join(f"{k}={changes[k]}" for k in sorted(changes)))
    return view(db, c)


BULK360 = "bulk360"  # in device_ids: Bulk360's 2-way number also receives the requests (ticked explicitly)


def _device_ids(db: Session, c: ApiClient, cfg: dict) -> list[str]:
    ids = cfg["device_ids"] or c.device_ids or []
    return ids or list(db.scalars(select(Device.id)))


def receiving_devices(db: Session, c: ApiClient, cfg: dict | None = None) -> list[Device]:
    cfg = cfg or config(c)
    return [d for d in (db.get(Device, i) for i in _device_ids(db, c, cfg) if i != BULK360)
            if d is not None and d.enabled]


def _numbers(db: Session, c: ApiClient, cfg: dict) -> list[dict]:
    """The numbers this app's users text: its phones' SIMs, and Bulk360's 2-way number if ticked."""
    from . import bulk360
    from .service import is_online
    out = [{"device_id": d.id, "number": d.sim_number, "label": d.label, "online": is_online(d)}
           for d in receiving_devices(db, c, cfg) if d.sim_number]
    if BULK360 in cfg["device_ids"]:
        num, ready = bulk360.mo_number(), bool(bulk360.mo_token())
        if num and ready:
            out.append({"device_id": BULK360, "number": num, "label": "Bulk360 2-way", "online": True})
    return out


def view(db: Session, c: ApiClient) -> dict:
    """The settings as an app sees them, with the numbers its users text."""
    cfg = config(c)
    numbers = _numbers(db, c, cfg)
    return {**{k: cfg[k] for k in DEFAULTS}, "available": enabled_globally(), "numbers": numbers,
            "reply_active": enabled_globally() and cfg["reply_enabled"] and bool(numbers),
            "inbound_active": enabled_globally() and cfg["inbound_enabled"] and bool(numbers)}


# --- inbound variant: the app starts a check, the user texts the code ---------------------------------
def start_inbound(db: Session, c: ApiClient, ttl_seconds: int | None = None) -> dict:
    cfg = config(c)
    if not enabled_globally() or not cfg["inbound_enabled"]:
        raise SmsOtpError(409, "OTP by SMS (inbound) is off for this app")
    numbers = [n["number"] for n in _numbers(db, c, cfg)]
    if not numbers:
        raise SmsOtpError(409, "no receiving number: set a phone's SIM number (Phones → Edit) or Bulk360's "
                               "2-way number (Bulk360 tab)")
    now = utcnow()
    ttl = max(60, min(ttl_seconds or cfg["ttl_seconds"], 3600))
    for _ in range(20):  # a code no live check of this app uses
        code = "".join(secrets.choice("0123456789") for _ in range(cfg["code_length"]))
        h = crypto.keyed_hash(f"{c.id}|in|{code}")
        if db.scalar(select(func.count()).select_from(Otp).where(
                Otp.client_id == c.id, Otp.code_hash == h, Otp.verified_at.is_(None), Otp.expires_at > now)) == 0:
            break
    else:
        raise SmsOtpError(503, "too many checks open; try again shortly")
    o = Otp(id=crypto.new_id("otp"), client_id=c.id, to_phone="", code_hash=h, source="sms_inbound",
            expires_at=now + timedelta(seconds=ttl))
    db.add(o)
    body = f"{cfg['keyword']} {code}"
    return {"id": o.id, "code": code, "keyword": cfg["keyword"], "sms_body": body, "send_to": numbers,
            "sms_uri": f"sms:{numbers[0]}?body={quote(body)}", "expires_at": iso(o.expires_at)}


# --- an SMS a phone received ----------------------------------------------------------------------------
def handle(db: Session, i: Inbound, d: Device | None) -> str | None:
    """If this SMS is an OTP request for an app, deal with it and say what was done (None: not one).
    d is the phone that received it; None: Bulk360's 2-way number."""
    if not enabled_globally():
        return None
    words = re.findall(r"[A-Za-z0-9]+", (i.body or "").upper())
    if not words:
        return None
    now = utcnow()
    apps = [(c, config(c)) for c in db.scalars(select(ApiClient).where(ApiClient.active.is_(True)))]
    apps = [(c, cfg) for c, cfg in apps if cfg["keyword"] and (cfg["reply_enabled"] or cfg["inbound_enabled"])
            and (d.id if d is not None else BULK360) in _device_ids(db, c, cfg)]
    if not apps:
        return None
    # Inbound variant: a code of a live check (the keyword before it is optional).
    match: tuple[ApiClient, dict, Otp | None] | None = None
    for c, cfg in apps:
        if not cfg["inbound_enabled"] or (words[0] != cfg["keyword"] and len(words) > 1):
            continue
        for w in words:
            if w.isdigit() and 4 <= len(w) <= 8:
                o = db.scalar(select(Otp).where(
                    Otp.client_id == c.id, Otp.source == "sms_inbound", Otp.verified_at.is_(None),
                    Otp.expires_at > now, Otp.code_hash == crypto.keyed_hash(f"{c.id}|in|{w}")))
                if o is not None:
                    match = (c, cfg, o)
                    break
        if match:
            break
    # Reply variant: the keyword (alone, or with words that are not a live code).
    if match is None:
        for c, cfg in apps:
            if cfg["reply_enabled"] and words[0] == cfg["keyword"]:
                match = (c, cfg, None)
                break
    if match is None:
        return None
    c, cfg, o = match
    i.client_id = c.id
    variant = "inbound" if o is not None else "reply"
    # The sender: a real number, in the app's countries, not asking too often.
    try:
        sender = phones.normalize(i.from_phone, get_settings().default_country_code)
    except phones.BadNumber:
        return _refuse(i, c, variant, "the sender is not a phone number")
    if not any(sender[1:].startswith(cc) for cc in cfg["countries"]):
        return _refuse(i, c, variant, "the sender's country is not allowed for this app", sender)
    recent = db.scalar(select(func.count()).select_from(Inbound).where(
        Inbound.client_id == c.id, Inbound.from_phone.in_({i.from_phone, sender}), Inbound.id != i.id,
        Inbound.handled.is_not(None), Inbound.created_at > now - timedelta(hours=1))) or 0
    if recent >= cfg["per_number_per_hour"]:
        return _refuse(i, c, variant, "too many requests from this number this hour", sender)
    if o is not None:
        o.to_phone, o.verified_at = sender, now
        webhooks.client_event(i, c, {"event": "otp.verified", "id": o.id, "phone": sender,
                                     "verified_at": iso(now), "inbound_id": i.id})
        i.handled = f"otp.verified {o.id}"
        return i.handled
    from .service import QueueError, otp_send
    try:
        new, m = otp_send(db, c, sender, length=cfg["code_length"], ttl_seconds=cfg["ttl_seconds"],
                          template=cfg["reply_template"])
    except QueueError as exc:
        return _refuse(i, c, variant, str(exc), sender)
    new.source = "sms_request"
    webhooks.client_event(i, c, {"event": "otp.requested", "id": new.id, "phone": sender, "message_id": m.id,
                                 "expires_at": iso(new.expires_at), "inbound_id": i.id})
    i.handled = f"otp.sent {new.id}"
    return i.handled


def _refuse(i: Inbound, c: ApiClient, variant: str, reason: str, sender: str | None = None) -> str:
    """No reply: nothing is sent to a number that failed a check."""
    i.handled = f"otp.refused: {reason}"[:120]
    webhooks.client_event(i, c, {"event": "otp.refused", "variant": variant, "phone": sender or i.from_phone,
                                 "reason": reason, "inbound_id": i.id})
    return i.handled
