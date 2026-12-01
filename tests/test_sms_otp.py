"""OTP by SMS request: users text the app's number (reply and inbound variants), switched per app."""
import pytest

from app import webhooks
from tests.conftest import ADMIN, new_app, pair_phone

SMS_ON = {"reply_enabled": True, "inbound_enabled": True, "keyword": "getride", "countries": ["60"]}


@pytest.fixture
def events(monkeypatch):
    got = []
    monkeypatch.setattr(webhooks, "_deliver", lambda url, secret, payload, target: got.append(payload))
    return got


def setup_app(client, install, **settings):
    dev, phone = pair_phone(client, install=install)
    app, key = new_app(client, device_ids=[dev], webhook_url="https://example.com/hook")
    r = client.patch("/v1/sms-otp", json={**SMS_ON, **settings}, headers=key)
    assert r.status_code == 200, r.text
    return dev, phone, key


def receive(client, phone, sender, body):
    assert client.post("/gateway/receive", json={"from": sender, "body": body}, headers=phone).status_code == 200


def wait_for(events, name):
    import time
    for _ in range(100):
        hit = [e for e in events if e["event"] == name]
        if hit:
            return hit
        time.sleep(0.01)
    return []


def inbox_row(client, sender):
    return next(i for i in client.get("/admin/api/inbox", headers=ADMIN).json()["messages"] if i["from"] == sender)


def test_settings_are_read_and_switched_by_the_app(client):
    dev, phone = pair_phone(client, install="so-0")
    _, key = new_app(client, device_ids=[dev])
    s = client.get("/v1/sms-otp", headers=key).json()
    assert s["reply_enabled"] is False and s["available"] is True and s["numbers"][0]["number"] == "+60111111111"
    assert client.patch("/v1/sms-otp", json={"reply_enabled": True}, headers=key).status_code == 422, "no keyword"
    assert client.patch("/v1/sms-otp", json={"reply_enabled": True, "keyword": "GR"}, headers=key).status_code == 422
    r = client.patch("/v1/sms-otp", json={**SMS_ON, "countries": ["+60", "65"]}, headers=key).json()
    assert r["keyword"] == "GETRIDE" and r["countries"] == ["60", "65"] and r["reply_active"] is True
    assert client.patch("/v1/sms-otp", json={"device_ids": [dev]}, headers=key).status_code == 422, "console only"
    off = client.patch("/v1/sms-otp", json={"reply_enabled": False, "inbound_enabled": False}, headers=key).json()
    assert off["reply_active"] is False and off["keyword"] == "GETRIDE", "settings kept while off"


def test_reply_variant_texts_a_code_back(client, events):
    _, phone, key = setup_app(client, "so-1")
    receive(client, phone, "0123000201", "  GetRide please ")
    jobs = client.post("/gateway/claim", json={}, headers=phone).json()
    job = next(j for j in jobs if j["to_phone"] == "+60123000201")
    assert job["channel"] == "otp"
    code = "".join(ch for ch in job["body"].split("code is ")[1] if ch.isdigit())[:6]
    ok = client.post("/v1/otp/verify", json={"to": "+60123000201", "code": code}, headers=key).json()
    assert ok["valid"] is True
    ev = wait_for(events, "otp.requested")
    assert ev and ev[0]["phone"] == "+60123000201"
    assert inbox_row(client, "0123000201")["handled"].startswith("otp.sent")
    assert not wait_for(events, "sms.received"), "an OTP request is not handed on as an ordinary SMS"


def test_inbound_variant_verifies_without_sending(client, events):
    _, phone, key = setup_app(client, "so-2")
    start = client.post("/v1/otp/inbound", json={}, headers=key)
    assert start.status_code == 201, start.text
    s = start.json()
    assert s["sms_body"] == f"GETRIDE {s['code']}" and s["send_to"] == ["+60111111111"]
    assert s["sms_uri"].startswith("sms:+60111111111?body=GETRIDE%20")
    assert client.get(f"/v1/otp/{s['id']}", headers=key).json()["verified"] is False
    receive(client, phone, "+60123000202", s["sms_body"])
    st = client.get(f"/v1/otp/{s['id']}", headers=key).json()
    assert st["verified"] is True and st["to"] == "+60123000202" and st["source"] == "sms_inbound"
    assert all(j["to_phone"] != "+60123000202" for j in client.post("/gateway/claim", json={}, headers=phone).json())
    assert wait_for(events, "otp.verified")[0]["phone"] == "+60123000202"
    v = client.post("/v1/otp/verify", json={"id": s["id"], "code": "x"}, headers=key).json()
    assert v["valid"] is True and v["to"] == "+60123000202"


def test_code_alone_also_works(client):
    _, phone, key = setup_app(client, "so-3")
    s = client.post("/v1/otp/inbound", headers=key).json()
    receive(client, phone, "+60123000203", s["code"])
    assert client.get(f"/v1/otp/{s['id']}", headers=key).json()["verified"] is True


def test_other_country_gets_no_reply(client, events):
    _, phone, key = setup_app(client, "so-4")
    receive(client, phone, "+6581234567", "GETRIDE")
    assert all(j["to_phone"] != "+6581234567" for j in client.post("/gateway/claim", json={}, headers=phone).json())
    handled = inbox_row(client, "+6581234567")["handled"]
    assert handled == "otp.refused: the sender's country is not allowed for this app"
    assert wait_for(events, "otp.refused")[0]["reason"].startswith("the sender's country")
    s = client.post("/v1/otp/inbound", headers=key).json()
    receive(client, phone, "+6581234567", s["sms_body"])
    assert client.get(f"/v1/otp/{s['id']}", headers=key).json()["verified"] is False


def test_names_and_short_codes_are_refused(client):
    _, phone, _ = setup_app(client, "so-5")
    receive(client, phone, "MAXIS", "GETRIDE")
    assert inbox_row(client, "MAXIS")["handled"] == "otp.refused: the sender is not a phone number"


def test_too_many_requests_an_hour(client):
    _, phone, _ = setup_app(client, "so-6", per_number_per_hour=2)
    for _ in range(3):
        receive(client, phone, "+60123000206", "GETRIDE")
    rows = [i for i in client.get("/admin/api/inbox", headers=ADMIN).json()["messages"] if i["from"] == "+60123000206"]
    assert sorted(r["handled"].split(" ")[0] for r in rows) == ["otp.refused:", "otp.sent", "otp.sent"]


def test_switched_off_is_an_ordinary_sms(client):
    _, phone, key = setup_app(client, "so-7")
    client.patch("/v1/sms-otp", json={"reply_enabled": False, "inbound_enabled": False}, headers=key)
    receive(client, phone, "+60123000207", "GETRIDE")
    assert inbox_row(client, "+60123000207")["handled"] is None
    assert client.post("/v1/otp/inbound", headers=key).status_code == 409


def test_server_switch_turns_it_all_off(client, monkeypatch):
    from app.config import get_settings
    _, phone, key = setup_app(client, "so-8")
    monkeypatch.setattr(get_settings(), "otp_by_sms", False)
    receive(client, phone, "+60123000208", "GETRIDE")
    assert inbox_row(client, "+60123000208")["handled"] is None
    assert client.get("/v1/sms-otp", headers=key).json()["available"] is False


def test_keyword_is_unique_per_phone_and_console_sets_phones(client):
    dev, _, key = setup_app(client, "so-9")
    app2, key2 = new_app(client, device_ids=[dev])
    assert client.patch("/v1/sms-otp", json=SMS_ON, headers=key2).status_code == 409
    other_dev, _ = pair_phone(client, install="so-9b")
    r = client.patch(f"/admin/api/clients/{app2['id']}/sms-otp", json={**SMS_ON, "device_ids": [other_dev]},
                     headers=ADMIN)
    assert r.status_code == 200 and [n["device_id"] for n in r.json()["numbers"]] == [other_dev]
