"""Signed webhook delivery, so a linked app learns what happened without polling.

Signature: X-GetSMS-Signature = "sha256=" + HMAC_SHA256(secret, f"{timestamp}.{body}")
Events: message.sent, message.failed, message.expired, message.delivered and message.undelivered
(Bulk360 delivery reports), sms.received.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time

import httpx
from sqlalchemy.orm import object_session

from . import phones
from .config import get_settings
from .db import ApiClient, Inbound, Message, after_commit, audit, iso, session_scope

log = logging.getLogger("getsms.webhooks")
_BACKOFF = (0, 5, 30, 120)


def sign(secret: bytes, timestamp: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret, timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def message_payload(m: Message) -> dict:
    # Never the text: an OTP must not travel further than it has to.
    return {
        "event": f"message.{m.status}",
        "id": m.id,
        "external_ref": m.external_ref,
        "to": m.to_phone,
        "status": m.status,
        "error": m.error,
        "attempts": m.attempts,
        "device_id": m.device_id,
        "provider": m.provider,
        "delivery": m.delivery,
        "sent_at": iso(m.sent_at),
        "finished_at": iso(m.finished_at),
    }


def inbound_payload(i: Inbound) -> dict:
    return {
        "event": "sms.received",
        "id": i.id,
        "from": i.from_phone,
        "body": i.body,
        "device_id": i.device_id,
        "sim_number": i.device.sim_number if i.device else i.to_number,
        "provider": i.provider or "phone",
        "received_at": iso(i.received_at),
    }


def _deliver(url: str, secret: bytes, payload: dict, target: str) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode()
    outcome = "failed"
    for delay in _BACKOFF:
        time.sleep(delay)
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json", "User-Agent": "get.sms-webhook/1",
                   "X-GetSMS-Event": payload["event"], "X-GetSMS-Timestamp": ts,
                   "X-GetSMS-Signature": sign(secret, ts, body)}
        try:
            r = httpx.post(url, content=body, headers=headers, timeout=get_settings().webhook_timeout_seconds)
            if r.status_code < 300:
                outcome = "delivered"
                break
            outcome = f"http_{r.status_code}"
        except httpx.HTTPError as exc:
            outcome = type(exc).__name__
    try:
        with session_scope() as db:
            audit(db, "system", "webhook." + ("delivered" if outcome == "delivered" else "failed"), target,
                  f"{payload['event']} {outcome}")
    except Exception:  # noqa: BLE001
        log.exception("could not record webhook outcome")


def _send(owner: object, client: ApiClient | None, payload: dict, target: str) -> None:
    if client is None or not client.active or not client.webhook_url or not client.webhook_secret:
        return
    args = (client.webhook_url, client.webhook_secret.encode(), payload, target)

    def start() -> None:
        threading.Thread(target=_deliver, daemon=True, args=args).start()

    db = object_session(owner)
    if db is None:
        start()
    else:
        after_commit(db, start)


def client_event(owner: object, client: ApiClient, payload: dict) -> None:
    """Any other event for one app (OTP by SMS: otp.requested, otp.verified, otp.refused)."""
    _send(owner, client, payload, payload.get("id") or payload.get("inbound_id") or client.id)


def message_event(m: Message) -> None:
    _send(m, m.client, message_payload(m), m.id)


def delivery_event(m: Message) -> None:
    """Bulk360's delivery report: message.delivered or message.undelivered (the status stays "sent")."""
    payload = message_payload(m) | {"event": f"message.{m.delivery}", "delivery_error": m.delivery_error,
                                    "operator": m.operator, "delivered_at": iso(m.delivered_at)}
    _send(m, m.client, payload, m.id)


def inbound_event(i: Inbound, clients: list[ApiClient]) -> None:
    payload = inbound_payload(i)
    for c in clients:
        _send(i, c, payload, i.id)
    log.info("sms from %s handed to %d app(s)", phones.mask(i.from_phone), len(clients))
