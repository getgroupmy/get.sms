"""The Bulk360 route: sending, fallback from the phones, and delivery reports (Bulk360's API faked)."""
import itertools
from datetime import timedelta

import pytest

from app import bulk360
from app.config import get_settings
from app.db import Device, Message, session_scope, utcnow
from tests.conftest import ADMIN, new_app, pair_phone

DN_TOKEN = "dn-token-0123456789abcdefghij"
_refs = itertools.count(1)


class FakeBulk360:
    def __init__(self):
        self.calls: list[dict] = []
        self.answer = {"code": 200, "desc": "OK"}
        self.n = 0

    def post(self, url, data=None, timeout=None):  # noqa: ANN001
        self.calls.append(data)
        self.n = next(_refs)
        body = dict(self.answer)
        if body.get("code") == 200:
            body |= {"to": data["to"], "ref": f"78-1633193001.{self.n:04d}", "currency": "MYR", "balance": "187.92"}
        return _Resp(body)


class _Resp:
    def __init__(self, body):
        self.status_code = 200
        self._body = body

    def json(self):
        return self._body


@pytest.fixture
def b360(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "bulk360_key", "APPKEY")
    monkeypatch.setattr(s, "bulk360_secret", "APPSECRET")
    monkeypatch.setattr(s, "bulk360_dn_token", DN_TOKEN)
    fake = FakeBulk360()
    monkeypatch.setattr(bulk360.httpx, "post", fake.post)
    return fake


def _msg(mid):
    with session_scope() as db:
        m = db.get(Message, mid)
        db.expunge(m)
        return m


def _send(client, key, **kw):
    r = client.post("/v1/messages", json={"to": "+60123240066", "body": "Your code is 1234", **kw}, headers=key)
    assert r.status_code == 202, r.text
    return r.json()["id"]


def test_bulk360_route_needs_setting_up(client):
    _, key = new_app(client)
    r = client.post("/v1/messages", json={"to": "+60123240066", "body": "x", "route": "bulk360"}, headers=key)
    assert r.status_code == 503
    r = client.post("/admin/api/clients", json={"name": "paid", "route": "bulk360"}, headers=ADMIN)
    assert r.status_code == 422
    assert client.get("/bulk360/dn/whatever?msgid=1&status=DELIVERED").status_code == 404


def test_send_through_bulk360(client, b360):
    dev, phone = pair_phone(client, install="b360-phone")
    app, key = new_app(client, route="bulk360")
    assert app["route"] == "bulk360"
    mid = _send(client, key)
    # Phones never take a Bulk360 SMS.
    assert all(j["id"] != mid for j in client.post("/gateway/claim", json={}, headers=phone).json())
    bulk360.dispatch_once()
    m = _msg(mid)
    assert (m.status, m.provider, m.route) == ("sent", "bulk360", "bulk360") and m.provider_ref
    call = next(c for c in b360.calls if c["text"] == "Your code is 1234")
    assert call["to"] == "60123240066" and call["user"] == "APPKEY" and call["pass"] == "APPSECRET"
    got = client.get(f"/v1/messages/{mid}", headers=key).json()
    assert got["provider"] == "bulk360" and got["status"] == "sent"
    st = client.get("/admin/api/bulk360", headers=ADMIN).json()
    assert st["enabled"] and st["last_balance"] == "187.92" and st["delivery_report_url"].endswith(DN_TOKEN)


def test_delivery_reports(client, b360):
    _, key = new_app(client, route="bulk360")
    mid = _send(client, key)
    bulk360.dispatch_once()
    ref = _msg(mid).provider_ref
    assert client.get(f"/bulk360/dn/wrong-token-0123456789abcdef?msgid={ref}&status=DELIVERED").status_code == 404
    # Another number with this ref: ignored.
    r = client.get(f"/bulk360/dn/{DN_TOKEN}", params={"msgid": ref, "status": "DELIVERED", "msisdn": "60100000000"})
    assert r.json()["matched"] is False and _msg(mid).delivery is None
    # The per-number form ref-0, as Bulk360 sends for each recipient.
    r = client.get(f"/bulk360/dn/{DN_TOKEN}", params={"status": "DELIVERED", "error-code": "000",
                                                       "msisdn": "60123240066", "msgid": f"{ref}-0",
                                                       "operator": "digi"})
    assert r.status_code == 200 and r.json()["matched"]
    m = _msg(mid)
    assert (m.delivery, m.operator, m.delivery_error) == ("delivered", "digi", "000") and m.delivered_at
    # A SENT after DELIVERED is still delivered.
    client.get(f"/bulk360/dn/{DN_TOKEN}", params={"status": "SENT", "error-code": "20", "msgid": ref})
    assert _msg(mid).delivery == "delivered"
    assert client.get(f"/v1/messages/{mid}", headers=key).json()["delivery"] == "delivered"


def test_fallback_waits_for_an_online_phone_then_uses_bulk360(client, b360):
    dev, phone = pair_phone(client, install="b360-fallback")
    _, key = new_app(client, device_ids=[dev], route="fallback")
    mid = _send(client, key)
    bulk360.dispatch_once()
    assert _msg(mid).status == "queued", "the phone is online: it gets its chance first"
    with session_scope() as db:
        db.get(Message, mid).created_at = utcnow() - timedelta(seconds=get_settings().fallback_after_seconds + 1)
    bulk360.dispatch_once()
    m = _msg(mid)
    assert (m.status, m.provider, m.route) == ("sent", "bulk360", "bulk360")


def test_fallback_goes_at_once_when_no_phone_is_online(client, b360):
    dev, _ = pair_phone(client, install="b360-offline")
    with session_scope() as db:
        db.get(Device, dev).last_seen_at = utcnow() - timedelta(hours=1)
    _, key = new_app(client, device_ids=[dev], route="fallback")
    mid = _send(client, key)
    bulk360.dispatch_once()
    assert _msg(mid).status == "sent"


def test_fallback_after_the_phones_used_their_tries(client, b360):
    dev, phone = pair_phone(client, install="b360-tries")
    _, key = new_app(client, device_ids=[dev], route="fallback")
    mid = _send(client, key)
    for _ in range(get_settings().max_attempts):
        assert any(j["id"] == mid for j in client.post("/gateway/claim", json={}, headers=phone).json())
        client.post("/gateway/report", json={"id": mid, "ok": False, "error": "No mobile service."}, headers=phone)
    m = _msg(mid)
    # Handed to Bulk360 (the background round may already have sent it).
    assert m.route == "bulk360" and m.status in ("queued", "sending", "sent")
    bulk360.dispatch_once()
    assert _msg(mid).status == "sent"


def test_a_chosen_phone_never_falls_back(client, b360):
    dev, _ = pair_phone(client, install="b360-pinned")
    _, key = new_app(client, device_ids=[dev], route="fallback")
    mid = _send(client, key, device_id=dev)
    assert _msg(mid).route == "phones"


def test_message_route_overrides_the_app(client, b360):
    _, key = new_app(client)  # phones
    mid = _send(client, key, route="bulk360")
    bulk360.dispatch_once()
    assert _msg(mid).status == "sent"


def test_account_errors_fail_and_passing_errors_retry(client, b360):
    _, key = new_app(client, route="bulk360")
    b360.answer = {"code": 402, "desc": "Insufficient Account credit"}
    mid = _send(client, key)
    bulk360.dispatch_once()
    m = _msg(mid)
    assert m.status == "failed" and "out of credit" in m.error
    assert client.get("/admin/api/bulk360", headers=ADMIN).json()["last_error"]

    b360.answer = {"code": 500, "desc": "Internal server error"}
    mid = _send(client, key)
    bulk360.dispatch_once()
    m = _msg(mid)
    assert m.status == "queued" and "500" in m.error
    bulk360.dispatch_once()
    assert _msg(mid).attempts == 1, "not tried again straight away"
    b360.answer = {"code": 200, "desc": "OK"}
    with session_scope() as db:
        db.get(Message, mid).claimed_at = utcnow() - timedelta(seconds=bulk360.RETRY_SECONDS + 1)
    bulk360.dispatch_once()
    assert _msg(mid).status == "sent"


def test_app_route_can_be_changed_in_the_console(client, b360):
    app, _ = new_app(client)
    r = client.patch(f"/admin/api/clients/{app['id']}", json={"route": "fallback"}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["route"] == "fallback"


def test_the_token_never_reaches_the_access_log():
    import logging

    from app.routers.bulk360 import HideToken
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', (
        "127.0.0.1:1", "GET", f"/bulk360/dn/{DN_TOKEN}?msgid=1&status=DELIVERED", "1.1", 200), None)
    HideToken().filter(rec)
    line = rec.getMessage()
    assert DN_TOKEN not in line and "/bulk360/dn/***?msgid=1" in line


def test_delivery_report_as_a_form_post(client, b360):
    _, key = new_app(client, route="bulk360")
    mid = _send(client, key)
    bulk360.dispatch_once()
    ref = _msg(mid).provider_ref
    r = client.post(f"/bulk360/dn/{DN_TOKEN}", data={"msgid": ref, "status": "DELIVERED", "msisdn": "60123240066"})
    assert r.json()["matched"] is True and _msg(mid).delivery == "delivered"
