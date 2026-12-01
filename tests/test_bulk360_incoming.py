"""Bulk360 2-way: SMS sent to Bulk360's number reach get.sms at the Incoming Message Hook."""
import pytest
from sqlalchemy import text

from app import bulk360, webhooks
from app.db import session_scope
from tests.conftest import ADMIN, new_app


@pytest.fixture
def hook(client, monkeypatch):
    with session_scope() as db:
        db.execute(text("DELETE FROM settings WHERE key LIKE 'bulk360_mo%'"))
        db.execute(text("DELETE FROM bulk360_accounts"))
    url = client.post("/admin/api/bulk360/incoming-address", headers=ADMIN).json()["incoming_url"]
    client.put("/admin/api/bulk360/incoming-number", json={"number": "0362012345"}, headers=ADMIN)
    events = []
    monkeypatch.setattr(webhooks, "_deliver", lambda u, s, payload, t: events.append(payload))
    yield "/bulk360/mo/" + url.rsplit("/", 1)[1], events
    with session_scope() as db:
        db.execute(text("DELETE FROM settings WHERE key LIKE 'bulk360_mo%'"))


def inbox(client, sender):
    return [i for i in client.get("/admin/api/inbox", headers=ADMIN).json()["messages"] if i["from"] == sender]


def wait(events, name):
    import time
    for _ in range(100):
        hit = [e for e in events if e["event"] == name]
        if hit:
            return hit
        time.sleep(0.01)
    return []


def test_get_form_and_json_are_all_read(client, hook):
    path, _ = hook
    assert client.get(path, params={"from": "60123000701", "text": "Hello one", "msgid": "mo-1"}).json()["result"] == \
        "received"
    client.post(path, data={"msisdn": "60123000702", "message": "Hello two", "id": "mo-2"})
    client.post(path, json={"sender": "+60123000703", "msg": "Hello three", "moid": "mo-3"})
    for n, t in (("01", "one"), ("02", "two"), ("03", "three")):
        row = inbox(client, f"+601230007{n}")
        assert row and row[0]["body"] == f"Hello {t}" and row[0]["device"] is None


def test_same_message_twice_is_stored_once(client, hook):
    path, _ = hook
    for _ in range(2):
        r = client.get(path, params={"from": "60123000711", "text": "dup", "msgid": "mo-dup"})
    assert r.json()["result"] == "duplicate" and len(inbox(client, "+60123000711")) == 1


def test_unicode_hex_is_decoded(client, hook):
    path, _ = hook
    client.get(path, params={"from": "60123000712", "text": "00480061006C006F002000E9", "coding": "8"})
    assert inbox(client, "+60123000712")[0]["body"] == "Halo é"


def test_unknown_format_is_recorded_by_field_names(client, hook):
    path, _ = hook
    assert client.get(path, params={"weird": "x", "fields": "y"}).json()["result"] == "unrecognised"
    entries = client.get("/admin/api/audit", headers=ADMIN).json()["entries"]
    e = next(e for e in entries if e["action"] == "bulk360.incoming_unrecognised")
    assert "fields, weird" in e["detail"] and "x" not in e["detail"].split(": ", 1)[1].split(", ")


def test_wrong_or_missing_address_is_404(client, hook):
    assert client.get("/bulk360/mo/wrong-token-0123456789abcdefgh?from=1&text=x").status_code == 404


def test_apps_that_take_received_sms_get_it(client, hook):
    path, events = hook
    _, _ = new_app(client, receive_inbound=True, webhook_url="https://example.com/h")  # any phone: gets it
    client.get(path, params={"from": "60123000713", "text": "STOP", "msgid": "mo-13"})
    ev = wait(events, "sms.received")
    assert ev and ev[0]["provider"] == "bulk360" and ev[0]["sim_number"] == "+60362012345"


def test_otp_by_sms_through_the_bulk360_number(client, hook):
    path, events = hook
    app, key = new_app(client, webhook_url="https://example.com/h")
    r = client.patch(f"/admin/api/clients/{app['id']}/sms-otp", json={
        "inbound_enabled": True, "keyword": "BULKTEST", "countries": ["60"], "device_ids": ["bulk360"]},
        headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["numbers"] == [{"device_id": "bulk360", "number": "+60362012345", "label": "Bulk360 2-way",
                                    "online": True}]
    s = client.post("/v1/otp/inbound", headers=key).json()
    assert s["send_to"] == ["+60362012345"]
    client.get(path, params={"from": "60123000714", "text": s["sms_body"], "msgid": "mo-14"})
    st = client.get(f"/v1/otp/{s['id']}", headers=key).json()
    assert st["verified"] is True and st["to"] == "+60123000714"
    assert inbox(client, "+60123000714")[0]["handled"].startswith("otp.verified")


def test_parser_units():
    p = bulk360.parse_incoming({"From": "60123456789", "Text": "hi", "Timestamp": "2026-12-02 10:00:00"})
    assert p["from"] == "+60123456789" and p["text"] == "hi"
    assert p["received_at"].isoformat() == "2026-12-02T02:00:00", "Malaysian time to UTC"
    assert bulk360.parse_incoming({"text": "no sender"}) is None
    assert bulk360.parse_incoming({"from": "MAXIS", "text": "promo"})["from"] == "MAXIS"
