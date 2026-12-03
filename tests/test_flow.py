"""The whole loop, as the gateway app and a linked app see it."""
from datetime import timedelta

from app import service
from app.db import Message, session_scope, utcnow
from tests.conftest import ADMIN, new_app, pair_phone


def test_health_and_console_need_sign_in(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["service"] == "get.sms"
    assert client.get("/admin/api/overview").status_code == 401
    assert client.get("/admin").status_code == 200
    assert client.get("/guide").status_code == 200


def test_pairing(client):
    code = client.post("/admin/api/devices/pair-code", json={"label": "Pair test"}, headers=ADMIN).json()["code"]
    assert len(code) == 9 and code[4] == "-"
    bad = client.post("/gateway/pair", json={"code": "AAAA-AAAA", "device_id": "x"})
    assert bad.status_code == 400 and bad.json()["error"] == "GATEWAY_PAIR_CODE"
    ok = client.post("/gateway/pair", json={"code": code.lower(), "device_id": "pair-install"})
    assert ok.status_code == 200 and len(ok.json()["key"]) >= 32
    again = client.post("/gateway/pair", json={"code": code, "device_id": "pair-install"})
    assert again.status_code == 400, "a code works once"
    hb = client.post("/gateway/heartbeat", json={"app_version": "1.0.0"}, headers={"X-Device-Key": ok.json()["key"]})
    assert hb.json()["id"] == ok.json()["device"] and 5 <= hb.json()["poll_max_seconds"] <= 60


def test_unknown_key_is_refused_with_the_code_the_app_knows(client):
    r = client.post("/gateway/heartbeat", json={}, headers={"X-Device-Key": "nope"})
    assert r.status_code == 401 and r.json()["error"] == "GATEWAY_KEY_INVALID"


def test_send_claim_report(client):
    dev, phone = pair_phone(client, install="flow-1")
    app, key = new_app(client, device_ids=[dev])
    r = client.post("/v1/messages", json={"to": "012-345 6789", "body": "Hello", "external_ref": "ride-1"}, headers=key)
    assert r.status_code == 202, r.text
    msg = r.json()
    assert msg["to"] == "+60123456789" and msg["status"] == "queued"

    jobs = client.post("/gateway/claim", json={"limit": 10}, headers=phone).json()
    job = next(j for j in jobs if j["id"] == msg["id"])
    assert job == {"id": msg["id"], "channel": "transactional", "to_phone": "+60123456789",
                   "body": "RM0 GET.ride: Hello", "attempts": 1}
    assert client.get(f"/v1/messages/{msg['id']}", headers=key).json()["status"] == "sending"
    # Claimed once: a second ask does not hand it out again.
    assert all(j["id"] != msg["id"] for j in client.post("/gateway/claim", json={}, headers=phone).json())

    client.post("/gateway/report", json={"id": msg["id"], "ok": True}, headers=phone)
    got = client.get(f"/v1/messages/{msg['id']}", headers=key).json()
    assert got["status"] == "sent" and got["device_id"] == dev and got["sent_at"]
    # A repeated report (the phone lost the answer) changes nothing.
    assert client.post("/gateway/report", json={"id": msg["id"], "ok": False}, headers=phone).json()["status"] is None


def test_failure_goes_back_to_the_queue_then_fails(client):
    dev, phone = pair_phone(client, install="flow-2")
    _, key = new_app(client, device_ids=[dev])
    mid = client.post("/v1/messages", json={"to": "+60123000001", "body": "x"}, headers=key).json()["id"]
    for attempt in (1, 2, 3):
        jobs = [j for j in client.post("/gateway/claim", json={}, headers=phone).json() if j["id"] == mid]
        assert jobs and jobs[0]["attempts"] == attempt
        client.post("/gateway/report", json={"id": mid, "ok": False, "error": "No mobile service."}, headers=phone)
    got = client.get(f"/v1/messages/{mid}", headers=key).json()
    assert got["status"] == "failed" and got["error"] == "No mobile service."


def test_an_app_only_reaches_its_phones(client):
    dev_a, phone_a = pair_phone(client, install="route-a")
    dev_b, phone_b = pair_phone(client, install="route-b")
    _, key = new_app(client, device_ids=[dev_b])
    mid = client.post("/v1/messages", json={"to": "+60123000002", "body": "x"}, headers=key).json()["id"]
    assert all(j["id"] != mid for j in client.post("/gateway/claim", json={}, headers=phone_a).json())
    assert any(j["id"] == mid for j in client.post("/gateway/claim", json={}, headers=phone_b).json())


def test_paused_phone_takes_nothing(client):
    dev, phone = pair_phone(client, install="paused")
    _, key = new_app(client, device_ids=[dev])
    client.patch(f"/admin/api/devices/{dev}", json={"enabled": False}, headers=ADMIN)
    client.post("/v1/messages", json={"to": "+60123000003", "body": "x"}, headers=key)
    assert client.post("/gateway/claim", json={}, headers=phone).json() == []


def test_stale_claim_is_taken_again(client):
    dev, phone = pair_phone(client, install="stale")
    _, key = new_app(client, device_ids=[dev])
    mid = client.post("/v1/messages", json={"to": "+60123000004", "body": "x"}, headers=key).json()["id"]
    assert any(j["id"] == mid for j in client.post("/gateway/claim", json={}, headers=phone).json())
    with session_scope() as db:
        db.get(Message, mid).claimed_at = utcnow() - timedelta(minutes=10)
    again = [j for j in client.post("/gateway/claim", json={}, headers=phone).json() if j["id"] == mid]
    assert again and again[0]["attempts"] == 2


def test_expiry(client):
    dev, phone = pair_phone(client, install="expiry")
    _, key = new_app(client, device_ids=[dev])
    mid = client.post("/v1/messages", json={"to": "+60123000005", "body": "x"}, headers=key).json()["id"]
    with session_scope() as db:
        db.get(Message, mid).expires_at = utcnow() - timedelta(seconds=1)
    assert all(j["id"] != mid for j in client.post("/gateway/claim", json={}, headers=phone).json())
    service.housekeeping()
    assert client.get(f"/v1/messages/{mid}", headers=key).json()["status"] == "expired"


def test_cancel(client):
    _, key = new_app(client)
    mid = client.post("/v1/messages", json={"to": "+60123000006", "body": "x"}, headers=key).json()["id"]
    assert client.delete(f"/v1/messages/{mid}", headers=key).json()["status"] == "cancelled"
    assert client.delete(f"/v1/messages/{mid}", headers=key).status_code == 409


def test_batch_is_all_or_nothing(client):
    _, key = new_app(client)
    r = client.post("/v1/messages/batch", json={"messages": [{"to": "+60123000007", "body": "a"},
                                                             {"to": "nope", "body": "b"}]}, headers=key)
    assert r.status_code == 422 and "messages[1]" in r.json()["detail"]
    assert client.get("/v1/messages", headers=key).json()["messages"] == []
    ok = client.post("/v1/messages/batch", json={"messages": [{"to": "+60123000007", "body": "a"}] * 3}, headers=key)
    assert len(ok.json()["messages"]) == 3


def test_daily_limit(client):
    _, key = new_app(client, daily_limit=2)
    for _ in range(2):
        assert client.post("/v1/messages", json={"to": "+60123000008", "body": "x"}, headers=key).status_code == 202
    assert client.post("/v1/messages", json={"to": "+60123000008", "body": "x"}, headers=key).status_code == 429


def test_otp_first_in_queue(client):
    dev, phone = pair_phone(client, install="otp-order")
    _, key = new_app(client, device_ids=[dev])
    client.post("/v1/messages", json={"to": "+60123000009", "body": "promo", "channel": "marketing"}, headers=key)
    otp = client.post("/v1/otp", json={"to": "+60123000009"}, headers=key).json()
    jobs = client.post("/gateway/claim", json={"limit": 2}, headers=phone).json()
    assert jobs[0]["id"] == otp["message_id"] and jobs[0]["channel"] == "otp"


def test_inbound_reaches_apps_that_take_it(client):
    dev, phone = pair_phone(client, install="inbound")
    _, key_in = new_app(client, device_ids=[dev], receive_inbound=True)
    _, key_off = new_app(client, device_ids=[dev])
    r = client.post("/gateway/receive", json={"from": "+60199999999", "body": "STOP",
                                              "received_at": "2026-12-01T10:00:00Z"}, headers=phone)
    assert r.status_code == 200
    got = client.get("/v1/inbox", headers=key_in).json()["messages"]
    assert got[0]["from"] == "+60199999999" and got[0]["body"] == "STOP"
    assert got[0]["received_at"].startswith("2026-12-01T10:00:00")
    assert client.get("/v1/inbox", headers=key_off).status_code == 403


def test_bad_key(client):
    assert client.post("/v1/messages", json={"to": "+60123456789", "body": "x"},
                       headers={"X-API-Key": "sk_wrong"}).status_code == 401


def test_bearer_key_works(client):
    app, key = new_app(client)
    r = client.get("/v1/me", headers={"Authorization": "Bearer " + key["X-API-Key"]})
    assert r.status_code == 200 and r.json()["id"] == app["id"]


def test_removed_phone_is_unpaired_and_its_sms_requeued(client):
    dev, phone = pair_phone(client, install="removed")
    _, key = new_app(client, device_ids=[dev])
    mid = client.post("/v1/messages", json={"to": "+60123000010", "body": "x"}, headers=key).json()["id"]
    client.post("/gateway/claim", json={}, headers=phone)
    assert client.delete(f"/admin/api/devices/{dev}", headers=ADMIN).status_code == 204
    assert client.post("/gateway/heartbeat", json={}, headers=phone).json()["error"] == "GATEWAY_KEY_INVALID"
    assert client.get(f"/v1/messages/{mid}", headers=key).json()["status"] == "queued"


def test_message_text_is_encrypted_at_rest(client):
    _, key = new_app(client)
    mid = client.post("/v1/messages", json={"to": "+60123000011", "body": "secret text 42"}, headers=key).json()["id"]
    from sqlalchemy import text
    with session_scope() as db:
        raw = db.execute(text("select body from messages where id = :i"), {"i": mid}).scalar()
    assert b"secret text 42" not in raw


def test_phone_name_follows_the_app_unless_named_in_the_console(client):
    code = client.post("/admin/api/devices/pair-code", json={}, headers=ADMIN).json()["code"]
    r = client.post("/gateway/pair", json={"code": code, "device_id": "name-1"}).json()
    phone = {"X-Device-Key": r["key"]}

    def name():
        return next(d for d in client.get("/admin/api/devices", headers=ADMIN).json()["devices"]
                    if d["id"] == r["device"])["label"]
    assert name() == "Gateway phone", "no name anywhere at pairing"
    client.post("/gateway/heartbeat", json={"label": "Office Huawei"}, headers=phone)
    assert name() == "Office Huawei", "the name typed in the app after pairing"
    client.post("/gateway/heartbeat", json={"label": "Office Huawei 2"}, headers=phone)
    assert name() == "Office Huawei 2", "renamed in the app"
    client.patch(f"/admin/api/devices/{r['device']}", json={"label": "Front desk"}, headers=ADMIN)
    client.post("/gateway/heartbeat", json={"label": "Office Huawei 2"}, headers=phone)
    assert name() == "Front desk", "the console's name wins"
    client.patch(f"/admin/api/devices/{r['device']}", json={"label": ""}, headers=ADMIN)
    client.post("/gateway/heartbeat", json={"label": "Office Huawei 3"}, headers=phone)
    assert name() == "Office Huawei 3", "cleared in the console: the app's name again"


def test_name_on_the_pairing_code_is_kept(client):
    code = client.post("/admin/api/devices/pair-code", json={"label": "Maxis line"}, headers=ADMIN).json()["code"]
    r = client.post("/gateway/pair", json={"code": code, "device_id": "name-2", "label": "Whatever"}).json()
    client.post("/gateway/heartbeat", json={"label": "Something else"}, headers={"X-Device-Key": r["key"]})
    d = next(d for d in client.get("/admin/api/devices", headers=ADMIN).json()["devices"] if d["id"] == r["device"])
    assert d["label"] == "Maxis line"
