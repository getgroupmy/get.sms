"""Several Bulk360 accounts from the console: order, failover on account errors, pinning, secrets."""
import pytest
from sqlalchemy import text

from app import bulk360
from app.db import Message, session_scope
from tests.conftest import ADMIN, new_app


class FakeBulk360:
    """Answers per APP_KEY: 200 unless told otherwise."""

    def __init__(self):
        self.calls: list[dict] = []
        self.answers: dict[str, dict] = {}
        self.n = 0

    def post(self, url, data=None, timeout=None):  # noqa: ANN001
        self.calls.append(data)
        self.n += 1
        body = dict(self.answers.get(data["user"], {"code": 200, "desc": "OK"}))
        if body["code"] == 200:
            body |= {"ref": f"ref-{data['user']}-{self.n}", "currency": "MYR", "balance": "10.00"}
        return _Resp(body)

    def get(self, url, params=None, timeout=None):  # noqa: ANN001
        return _Resp({"status": "success", "description": {"currency": "MYR", "balance": "42.50",
                                                             "country": "MYS", "credits": 531}})


class _Resp:
    def __init__(self, body):
        import json
        self.status_code = 200
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


@pytest.fixture
def fake(monkeypatch):
    f = FakeBulk360()
    monkeypatch.setattr(bulk360.httpx, "post", f.post)
    monkeypatch.setattr(bulk360.httpx, "get", f.get)
    with session_scope() as db:  # each test starts without console accounts
        db.execute(text("DELETE FROM bulk360_accounts"))
    yield f
    with session_scope() as db:  # and leaves none for other tests
        db.execute(text("DELETE FROM bulk360_accounts"))
        db.execute(text("DELETE FROM settings WHERE key = 'bulk360_dn_token'"))


def add(client, name, key, secret="S3cret-value"):
    r = client.post("/admin/api/bulk360/accounts", json={"name": name, "app_key": key, "app_secret": secret},
                    headers=ADMIN)
    assert r.status_code == 201, r.text
    return r.json()


def send(client, key):
    r = client.post("/v1/messages", json={"to": "+60123000901", "body": "hello", "route": "bulk360"}, headers=key)
    assert r.status_code == 202, r.text
    return r.json()["id"]


def msg(mid):
    with session_scope() as db:
        m = db.get(Message, mid)
        return m.status, m.bulk360_account, m.error


def test_no_account_no_route(client, fake):
    _, key = new_app(client)
    r = client.post("/v1/messages", json={"to": "+60123000900", "body": "x", "route": "bulk360"}, headers=key)
    assert r.status_code == 503
    assert client.get("/admin/api/bulk360", headers=ADMIN).json()["enabled"] is False


def test_add_list_never_shows_the_secret(client, fake):
    a = add(client, "Main", "KEYMAIN123", "very-secret-value")
    s = client.get("/admin/api/bulk360", headers=ADMIN).json()
    assert s["enabled"] is True and [x["name"] for x in s["accounts"]] == ["Main"]
    assert "very-secret-value" not in str(s) and a["key_prefix"] == "KEYMAI…"
    with session_scope() as db:  # encrypted at rest
        raw = db.execute(text("select app_secret from bulk360_accounts")).scalar()
    assert b"very-secret-value" not in raw
    assert client.post("/admin/api/bulk360/accounts", json={"name": "Again", "app_key": "KEYMAIN123",
                                                            "app_secret": "x" * 8}, headers=ADMIN).status_code == 409


def test_failover_to_the_next_account_on_an_account_error(client, fake):
    a1, a2 = add(client, "First", "KEYONE"), add(client, "Second", "KEYTWO")
    fake.answers["KEYONE"] = {"code": 402, "desc": "Insufficient Account credit"}
    _, key = new_app(client)
    mid = send(client, key)
    bulk360.dispatch_once()
    assert msg(mid)[:2] == ("sent", a2["id"])
    assert [c["user"] for c in fake.calls[-2:]] == ["KEYONE", "KEYTWO"]
    first = next(x for x in client.get("/admin/api/bulk360", headers=ADMIN).json()["accounts"] if x["id"] == a1["id"])
    assert "out of credit" in first["last_error"]


def test_content_refusal_does_not_fail_over(client, fake):
    add(client, "First", "KEYONE")
    add(client, "Second", "KEYTWO")
    fake.answers["KEYONE"] = {"code": 406, "desc": "Content not approved"}
    _, key = new_app(client)
    mid = send(client, key)
    bulk360.dispatch_once()
    st, _, err = msg(mid)
    assert st == "failed" and "406" in err and all(c["user"] != "KEYTWO" for c in fake.calls)


def test_all_accounts_failing_fails_the_message(client, fake):
    add(client, "First", "KEYONE")
    add(client, "Second", "KEYTWO")
    fake.answers |= {"KEYONE": {"code": 402, "desc": "credit"}, "KEYTWO": {"code": 412, "desc": "suspended"}}
    _, key = new_app(client)
    mid = send(client, key)
    bulk360.dispatch_once()
    assert msg(mid)[0] == "failed"


def test_order_and_disable(client, fake):
    a1, a2 = add(client, "First", "KEYONE"), add(client, "Second", "KEYTWO")
    client.post("/admin/api/bulk360/order", json={"ids": [a2["id"], a1["id"]]}, headers=ADMIN)
    _, key = new_app(client)
    bulk360.dispatch_once()
    mid = send(client, key)
    bulk360.dispatch_once()
    assert msg(mid)[1] == a2["id"], "the account moved first is tried first"
    client.patch(f"/admin/api/bulk360/accounts/{a2['id']}", json={"enabled": False}, headers=ADMIN)
    mid = send(client, key)
    bulk360.dispatch_once()
    assert msg(mid)[1] == a1["id"], "a switched-off account is skipped"


def test_app_pinned_to_one_account(client, fake):
    add(client, "First", "KEYONE")
    a2 = add(client, "get.ride's", "KEYTWO")
    app, key = new_app(client)
    r = client.patch(f"/admin/api/clients/{app['id']}", json={"bulk360_account_id": a2["id"]}, headers=ADMIN)
    assert r.json()["bulk360_account_id"] == a2["id"]
    mid = send(client, key)
    bulk360.dispatch_once()
    assert msg(mid)[1] == a2["id"]
    client.patch(f"/admin/api/bulk360/accounts/{a2['id']}", json={"enabled": False}, headers=ADMIN)
    mid = send(client, key)
    bulk360.dispatch_once()
    st, _, err = msg(mid)
    assert st == "failed" and "switched off" in err, "pinned: no silent switch to another account's bill"
    client.delete(f"/admin/api/bulk360/accounts/{a2['id']}", headers=ADMIN)
    assert next(c for c in client.get("/admin/api/clients", headers=ADMIN).json()["clients"]
                if c["id"] == app["id"])["bulk360_account_id"] is None


def test_balance_check_per_account(client, fake):
    a = add(client, "Main", "KEYMAIN")
    r = client.post(f"/admin/api/bulk360/accounts/{a['id']}/balance", headers=ADMIN).json()
    assert r["balance"] == "42.50" and r["currency"] == "MYR"


def test_delivery_address_from_the_console(client, fake):
    add(client, "Main", "KEYMAIN")
    r = client.post("/admin/api/bulk360/delivery-address", headers=ADMIN)
    url = r.json()["delivery_report_url"]
    token = url.rsplit("/", 1)[1]
    assert len(token) == 48 and client.get("/admin/api/bulk360", headers=ADMIN).json()["delivery_report_url"] == url
    assert client.get(f"/bulk360/dn/{token}?msgid=nothing&status=DELIVERED").json()["ok"] is True
    assert client.get("/bulk360/dn/wrong-token-0123456789abcdef?msgid=x").status_code == 404
    new = client.post("/admin/api/bulk360/delivery-address", headers=ADMIN).json()["delivery_report_url"]
    assert new != url and client.get(f"/bulk360/dn/{token}?msgid=x").status_code == 404, "the old address stops"


def test_only_owners_and_admins_manage(client, fake):
    client.post("/admin/api/users", json={"username": "op360", "password": "long-password-9", "role": "operator"},
                headers=ADMIN)
    client.post("/admin/session/login", json={"username": "op360", "password": "long-password-9"})
    s = client.get("/admin/api/bulk360").json()
    assert s["can_manage"] is False and "delivery_report_url" not in s
    assert client.post("/admin/api/bulk360/accounts", json={"name": "x", "app_key": "KKKK", "app_secret": "SSSS"}
                       ).status_code == 403
    client.post("/admin/session/logout")
    client.cookies.clear()


def test_balance_answers_as_bulk360_documents_them():
    answer = '{"status": "success", "description": {"currency": "MYR", "balance": "935.0378"}}'
    ok, err = bulk360.read_balance(200, answer)
    assert ok == {"balance": "935.0378", "currency": "MYR", "credits": None} and err is None
    # Bulk360's own example is not valid JSON: the balance is still read.
    ok, _ = bulk360.read_balance(200, '{"status": success, "description": {"currency": "MYR", "balance": "935.0378",}}')
    assert ok["balance"] == "935.0378" and ok["currency"] == "MYR"
    none, err = bulk360.read_balance(200, '{"status": 401, "description": "Invalid Username or password"}')
    assert none is None and err.startswith("Bulk360 401: Invalid Username or password") and "wrong" in err
    none, err = bulk360.read_balance(200, '{"status": 403, "description": "Message API not enabled"}')
    assert "whitelist" in err
