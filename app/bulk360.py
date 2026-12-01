"""Bulk360 (sms.360.my): a paid route besides the gateway phones.

An SMS goes this way when its route is "bulk360", or when its route is "fallback" and no phone
sends it: none of the app's phones is online, nobody took it within fallback_after_seconds, or
the phones used up their tries. Phones never take an SMS whose route is "bulk360".

- Sending: Bulk360's HTTP API v3.0 (POST send.php with user=APP_KEY, pass=APP_SECRET). Their 200
  only means "accepted": the SMS is then "sent" here, with Bulk360's reference id.
- Delivery: Bulk360 calls {public_url}/bulk360/dn/{SMS_BULK360_DN_TOKEN} with DELIVERED or
  UNDELIVERED (and SENT along the way). That fills the message's `delivery` and sends the app a
  message.delivered / message.undelivered webhook. A later SENT never undoes DELIVERED.
- Bulk360 only accepts calls from whitelisted IPs, so the server's outgoing IP must be on their
  Configurations > Whitelist IPs list (otherwise every send fails with 403).
- For Malaysian numbers Bulk360 puts "RM0 " in front of the text (4 of the 160 characters).
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import timedelta
from typing import NamedTuple

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import service, webhooks
from .config import get_settings
from .db import ApiClient, Device, Message, iso, session_scope, utcnow

log = logging.getLogger("getsms.bulk360")
_wake = threading.Event()
_send_lock = threading.Lock()  # one round at a time (the background loop and tests)

RETRY_SECONDS = 30  # a try that failed for a passing reason (network, Bulk360 500) is retried after this
STUCK_MINUTES = 5  # handed to Bulk360 with no answer recorded (get.sms stopped mid-call)
ROUND_LIMIT = 50
# Bulk360's answers that will not change by trying again.
PERMANENT = {400, 401, 402, 403, 405, 406, 407, 412, 413}
CODE_HELP = {
    401: "wrong SMS_BULK360_KEY or SMS_BULK360_SECRET",
    402: "the Bulk360 account is out of credit",
    403: "Bulk360's HTTP API is off, or this server's IP is not on its whitelist",
    406: "Bulk360 has not approved this message content",
    407: "Bulk360 found banned content and suspended the account",
    412: "the Bulk360 account is suspended, terminated or not activated",
    413: "the Bulk360 account is under observation, with limited features",
}

# What the console shows: the balance Bulk360 gave with the last send, and the last account error.
last: dict = {"balance": None, "currency": None, "at": None, "error": None, "error_at": None}


class Result(NamedTuple):
    ok: bool
    ref: str | None = None
    error: str | None = None
    permanent: bool = False


def wake() -> None:
    """Send what is waiting now rather than at the next round (an OTP should not wait)."""
    _wake.set()


def _credentials() -> dict:
    s = get_settings()
    return {"user": s.bulk360_key.strip(), "pass": s.bulk360_secret.strip()}


def send(to_phone: str, text: str) -> Result:
    """One SMS through Bulk360. The number goes without "+" (international format)."""
    s = get_settings()
    data = _credentials() | {"to": to_phone.lstrip("+"), "text": text, "detail": "1"}
    try:
        r = httpx.post(s.bulk360_url, data=data, timeout=20)
    except httpx.HTTPError as exc:
        return Result(False, error=f"Bulk360 could not be reached ({type(exc).__name__})")
    try:
        j = r.json()
    except ValueError:
        return Result(False, error=f"Bulk360 answered HTTP {r.status_code} without JSON")
    if not isinstance(j, dict):
        return Result(False, error="Bulk360 gave an answer get.sms does not understand")
    raw = str(j.get("code", "")).strip()
    code = int(raw) if raw.isdigit() else None
    if code == 200:
        if j.get("balance") is not None:
            last.update(balance=str(j.get("balance")), currency=j.get("currency"), at=iso(utcnow()))
        last.update(error=None, error_at=None)
        return Result(True, ref=str(j.get("ref") or "").strip()[:80] or None)
    desc = str(j.get("desc") or "").strip()[:200]
    error = f"Bulk360 {raw or r.status_code}: {desc or 'refused'}"
    if code in CODE_HELP:
        error += f" ({CODE_HELP[code]})"
        last.update(error=error, error_at=iso(utcnow()))
        log.warning("%s", error)
    return Result(False, error=error[:500], permanent=code in PERMANENT)


def _phone_ready(devices: list[Device], client: ApiClient | None, now) -> bool:  # noqa: ANN001
    ids = (client.device_ids if client else None) or []
    return any(d.enabled and service.is_online(d, now) and (not ids or d.id in ids) for d in devices)


def _pick(db: Session) -> list[str]:
    """Marks the SMS due for Bulk360 as being sent by it, and returns their ids."""
    s = get_settings()
    now = utcnow()
    late = now - timedelta(seconds=s.fallback_after_seconds)
    retry_after = now - timedelta(seconds=RETRY_SECONDS)
    rows = db.scalars(select(Message)
                      .where(Message.status == "queued", Message.expires_at > now,
                             or_(Message.route == "bulk360", Message.route == "fallback"))
                      .order_by(Message.priority, Message.created_at).limit(500)).all()
    devices: list[Device] | None = None
    picked: list[str] = []
    for m in rows:
        if m.route == "fallback":
            if m.pin_device_id:
                continue
            if m.created_at > late:
                devices = devices if devices is not None else list(db.scalars(select(Device)))
                if _phone_ready(devices, m.client, now):
                    continue  # a phone should take it soon
        elif m.claimed_at is not None and m.claimed_at > retry_after:
            continue  # its last try failed just now
        m.route, m.status, m.provider, m.device_id, m.claimed_at = "bulk360", "sending", "bulk360", None, now
        m.attempts += 1
        picked.append(m.id)
        if len(picked) >= ROUND_LIMIT:
            break
    return picked


def _stuck(db: Session) -> None:
    """Handed to Bulk360 but get.sms stopped before its answer: not sent again, in case it went."""
    since = utcnow() - timedelta(minutes=STUCK_MINUTES)
    for m in db.scalars(select(Message).where(Message.status == "sending", Message.provider == "bulk360",
                                              Message.provider_ref.is_(None), Message.claimed_at < since)):
        m.status, m.finished_at = "failed", utcnow()
        m.error = "get.sms stopped while handing it to Bulk360; not sent again in case it went out"
        webhooks.message_event(m)
        service._otp_failed(db, m)  # noqa: SLF001


def dispatch_once() -> int:
    """One round: send every SMS due for Bulk360. Returns how many were handed over."""
    if not get_settings().bulk360_enabled:
        return 0
    with _send_lock:
        with service._claim_lock, session_scope() as db:  # noqa: SLF001 - phones claim under the same lock
            _stuck(db)
            ids = _pick(db)
        done = 0
        for mid in ids:
            with session_scope() as db:
                m = db.get(Message, mid)
                to, text = (m.to_phone, m.body) if m else (None, None)
            if m is None:
                continue
            res = send(to, text) if text else Result(False, error="the text was erased", permanent=True)
            with session_scope() as db:
                m = db.get(Message, mid)
                if m is None or m.status != "sending" or m.provider != "bulk360":
                    continue
                now = utcnow()
                if res.ok:
                    m.status, m.provider_ref, m.sent_at, m.finished_at, m.error = "sent", res.ref, now, now, None
                    webhooks.message_event(m)
                    done += 1
                elif res.permanent or m.expires_at <= now:
                    m.status, m.finished_at, m.error = "failed", now, res.error
                    webhooks.message_event(m)
                    service._otp_failed(db, m)  # noqa: SLF001
                else:
                    m.status, m.error = "queued", res.error  # tried again after RETRY_SECONDS
        return done


def loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            dispatch_once()
        except Exception:  # noqa: BLE001
            log.exception("Bulk360 round failed")
        _wake.wait(3)
        _wake.clear()


# --- delivery reports -------------------------------------------------------------------------
_FINAL_DELIVERY = ("delivered", "undelivered")


def _digits(v: str | None) -> str:
    return "".join(ch for ch in (v or "") if ch.isdigit())


def _by_ref(db: Session, ref: str) -> Message | None:
    return db.scalar(select(Message).where(Message.provider_ref == ref, Message.provider == "bulk360")
                     .order_by(Message.created_at.desc()).limit(1))


def delivery_report(db: Session, msgid: str | None, status: str | None, error_code: str | None,
                    msisdn: str | None, operator: str | None) -> Message | None:
    """A delivery report Bulk360 forwarded. msgid is the send's ref, or ref-N for the Nth number."""
    ref = (msgid or "").strip()[:80]
    if not ref:
        return None
    m = _by_ref(db, ref)
    if m is None and (match := re.fullmatch(r"(.+)-(\d+)", ref)):
        m = _by_ref(db, match.group(1))
    if m is None:
        return None
    if msisdn and _digits(msisdn) != _digits(m.to_phone):
        log.warning("delivery report for %s names another number; ignored", m.id)
        return None
    st = (status or "").strip().lower()[:20]
    if not st:
        return m
    if m.delivery == "delivered" and st != "delivered":
        return m  # Bulk360: the last report counts, but a SENT after DELIVERED is still delivered
    changed = st != m.delivery
    m.delivery = st
    m.delivery_error = (error_code or "").strip()[:20] or None
    m.operator = (operator or "").strip().lower()[:20] or m.operator
    if st == "delivered" and m.delivered_at is None:
        m.delivered_at = utcnow()
    if changed and st in _FINAL_DELIVERY:
        webhooks.delivery_event(m)
    return m


def status() -> dict:
    s = get_settings()
    return {"enabled": s.bulk360_enabled, "delivery_reports": bool(s.bulk360_dn_token),
            "fallback_after_seconds": s.fallback_after_seconds} | {"last_" + k: v for k, v in last.items()}


def balance() -> dict:
    """The account balance, asked of Bulk360 now (or the last one a send returned)."""
    s = get_settings()
    if not s.bulk360_enabled:
        return {"balance": None, "error": "Bulk360 is not set up"}
    try:
        r = httpx.get(s.bulk360_balance_url, params=_credentials() | {"country": "MYS"}, timeout=15)
        j = r.json()
        if isinstance(j, dict) and j.get("balance") is not None:
            last.update(balance=str(j["balance"]), currency=j.get("currency"), at=iso(utcnow()))
            return {"balance": last["balance"], "currency": last["currency"], "at": last["at"], "source": "now"}
        err = f"Bulk360 {j.get('code', r.status_code)}: {j.get('desc', 'no balance in the answer')}" \
            if isinstance(j, dict) else "no balance in the answer"
    except (httpx.HTTPError, ValueError) as exc:
        err = f"Bulk360 could not be asked ({type(exc).__name__})"
    return {"balance": last["balance"], "currency": last["currency"], "at": last["at"], "source": "last_send",
            "error": err}
