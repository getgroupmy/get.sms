import hashlib
import hmac
import json

from app import webhooks
from tests.conftest import ADMIN, new_app, pair_phone


def _code_from_phone(client, phone, message_id):
    jobs = client.post("/gateway/claim", json={"limit": 50}, headers=phone).json()
    body = next(j["body"] for j in jobs if j["id"] == message_id)
    return "".join(ch for ch in body.split("code is ")[1] if ch.isdigit())[:6], body


def test_otp_send_and_verify(client):
    dev, phone = pair_phone(client, install="otp-1")
    _, key = new_app(client, device_ids=[dev], sender_name="GET.ride")
    o = client.post("/v1/otp", json={"to": "0123000100"}, headers=key)
    assert o.status_code == 202, o.text
    o = o.json()
    assert "code" not in o
    code, body = _code_from_phone(client, phone, o["message_id"])
    assert body.startswith("RM0 GET.ride: Your GET.ride code is ")
    wrong = client.post("/v1/otp/verify", json={"id": o["id"], "code": "000000" if code != "000000" else "111111"},
                        headers=key).json()
    assert wrong["valid"] is False and wrong["reason"] == "wrong_code"
    ok = client.post("/v1/otp/verify", json={"to": "+60123000100", "code": code}, headers=key).json()
    assert ok["valid"] is True
    assert client.post("/v1/otp/verify", json={"id": o["id"], "code": code}, headers=key).json()["reason"] == \
        "already_used"


def test_otp_attempt_limit_and_newest_only(client):
    dev, phone = pair_phone(client, install="otp-2")
    _, key = new_app(client, device_ids=[dev])
    first = client.post("/v1/otp", json={"to": "+60123000101"}, headers=key).json()
    second = client.post("/v1/otp", json={"to": "+60123000101", "length": 4}, headers=key).json()
    code1, _ = _code_from_phone(client, phone, first["message_id"])
    assert client.post("/v1/otp/verify", json={"id": first["id"], "code": code1}, headers=key).json()["reason"] == \
        "expired", "a newer code replaces the older one"
    for _ in range(5):
        client.post("/v1/otp/verify", json={"id": second["id"], "code": "99999"}, headers=key)
    assert client.post("/v1/otp/verify", json={"id": second["id"], "code": "1"}, headers=key).json()["reason"] == \
        "too_many_attempts"


def test_otp_template_needs_code(client):
    _, key = new_app(client)
    assert client.post("/v1/otp", json={"to": "+60123000102", "template": "hi"}, headers=key).status_code == 422


def test_otp_of_another_app_is_not_found(client):
    _, key_a = new_app(client)
    _, key_b = new_app(client)
    o = client.post("/v1/otp", json={"to": "+60123000103"}, headers=key_a).json()
    assert client.post("/v1/otp/verify", json={"id": o["id"], "code": "123456"}, headers=key_b).json()["reason"] == \
        "not_found"


def test_webhook_signature():
    body = json.dumps({"event": "message.sent"}).encode()
    sig = webhooks.sign(b"whsec_x", "1700000000", body)
    assert sig == "sha256=" + hmac.new(b"whsec_x", b"1700000000." + body, hashlib.sha256).hexdigest()


def test_webhook_fires_after_commit(client, monkeypatch):
    calls = []
    monkeypatch.setattr(webhooks, "_deliver", lambda url, secret, payload, target: calls.append(payload))
    dev, phone = pair_phone(client, install="hook")
    _, key = new_app(client, device_ids=[dev], webhook_url="https://example.com/hook")
    mid = client.post("/v1/messages", json={"to": "+60123000104", "body": "x"}, headers=key).json()["id"]
    client.post("/gateway/claim", json={}, headers=phone)
    client.post("/gateway/report", json={"id": mid, "ok": True}, headers=phone)
    import time
    for _ in range(50):
        if calls:
            break
        time.sleep(0.02)
    assert calls and calls[0]["event"] == "message.sent" and calls[0]["id"] == mid and "body" not in calls[0]


def test_console_users_and_roles(client):
    r = client.post("/admin/api/users", json={"username": "ops", "password": "long-password-1", "role": "operator"},
                    headers=ADMIN)
    assert r.status_code == 201
    login = client.post("/admin/session/login", json={"username": "ops", "password": "long-password-1"})
    assert login.status_code == 200
    me = client.get("/admin/session/me").json()
    assert me["role"] == "operator" and "messages.body" not in me["permissions"]
    assert client.get("/admin/api/devices").status_code == 200
    assert client.post("/admin/api/clients", json={"name": "x"}).status_code == 403
    assert client.get("/admin/api/users").status_code == 403
    client.post("/admin/session/logout")
    client.cookies.clear()
    assert client.get("/admin/api/devices").status_code == 401
    wrong = client.post("/admin/session/login", json={"username": "ops", "password": "wrong-password"})
    assert wrong.status_code == 401


def test_developer_sees_only_own_apps(client):
    client.post("/admin/api/users", json={"username": "dev1", "password": "long-password-2", "role": "developer"},
                headers=ADMIN)
    new_app(client)  # made with the admin token: not dev1's
    client.post("/admin/session/login", json={"username": "dev1", "password": "long-password-2"})
    mine = client.post("/admin/api/clients", json={"name": "dev1 app"})
    assert mine.status_code == 201
    names = [c["name"] for c in client.get("/admin/api/clients").json()["clients"]]
    assert names == ["dev1 app"]
    client.post("/admin/session/logout")
    client.cookies.clear()


def test_console_send_and_log(client):
    r = client.post("/admin/api/messages", json={"to": "+60123000105", "body": "test from console"}, headers=ADMIN)
    assert r.status_code == 422 and "brand" in r.json()["detail"]
    r = client.post("/admin/api/messages", json={"to": "+60123000105", "body": "test from console",
                                                 "brand_name": "GET"}, headers=ADMIN)
    assert r.status_code == 202
    log = client.get("/admin/api/messages", params={"q": "+60123000105"}, headers=ADMIN).json()
    assert log["total"] == 1 and log["messages"][0]["app"] == "console"
    assert log["messages"][0]["body"] == "test from console"
    assert client.post(f"/admin/api/messages/{r.json()['id']}/cancel", headers=ADMIN).json()["status"] == "cancelled"


def test_rotate_key(client):
    app, key = new_app(client)
    new = client.post(f"/admin/api/clients/{app['id']}/rotate-key", headers=ADMIN).json()["api_key"]
    assert client.get("/v1/me", headers=key).status_code == 401
    assert client.get("/v1/me", headers={"X-API-Key": new}).status_code == 200


def test_overview_and_audit(client):
    o = client.get("/admin/api/overview", headers=ADMIN).json()
    assert {"last_24h", "queue", "devices"} <= set(o)
    a = client.get("/admin/api/audit", headers=ADMIN).json()
    assert a["chain"]["ok"] is True and a["entries"]


def test_otp_digits_shown_to_owners_only(client):
    _, key = new_app(client)
    client.post("/v1/otp", json={"to": "+60123000106"}, headers=key)
    q = {"q": "+60123000106"}
    row = client.get("/admin/api/messages", params=q, headers=ADMIN).json()["messages"][0]
    assert row["channel"] == "otp" and any(ch.isdigit() for ch in row["body"].split("expires")[0]), "owner sees it"
    client.post("/admin/api/users", json={"username": "adm1", "password": "long-password-4", "role": "admin"},
                headers=ADMIN)
    client.post("/admin/session/login", json={"username": "adm1", "password": "long-password-4"})
    row = client.get("/admin/api/messages", params=q).json()["messages"][0]
    assert "•" in row["body"] and not any(ch.isdigit() for ch in row["body"].split("expires")[0]), "admin does not"
    client.post("/admin/session/logout")
    client.cookies.clear()
