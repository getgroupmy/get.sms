"""Updates signed with another key: offered only to phones whose app has the same key."""
from app import apkinfo
from tests.conftest import ADMIN, pair_phone
from tests.test_apk import fake_apk

KEY_A, KEY_B = "a" * 64, "b" * 64


def upload(client, monkeypatch, code, cert):
    monkeypatch.setattr(apkinfo, "cert_sha256", lambda path: cert)
    assert client.put("/admin/api/apk", content=fake_apk(code), headers=ADMIN).status_code == 200


def hb(client, phone, build, **kw):
    return client.post("/gateway/heartbeat", json={"app_build": build, **kw}, headers=phone).json()


def state(client, dev):
    return next(d for d in client.get("/admin/api/devices", headers=ADMIN).json()["devices"] if d["id"] == dev)


def test_same_key_is_offered(client, monkeypatch):
    dev, phone = pair_phone(client, install="sig-1")
    upload(client, monkeypatch, 50, KEY_A)
    assert hb(client, phone, 49, app_cert=KEY_A)["update"]["version_code"] == 50
    assert state(client, dev)["update_state"] == "available"


def test_other_key_is_not_offered_and_shows_needs_reinstall(client, monkeypatch):
    dev, phone = pair_phone(client, install="sig-2")
    upload(client, monkeypatch, 60, KEY_B)
    assert hb(client, phone, 59, app_cert=KEY_A)["update"] is None
    d = state(client, dev)
    assert d["update_state"] == "needs_reinstall" and d["update_available"] is False
    r = client.post(f"/admin/api/devices/{dev}/update", headers=ADMIN)
    assert r.status_code == 409 and "signed with another key" in r.json()["detail"]
    assert hb(client, phone, 60, app_cert=KEY_B)["update"] is None, "reinstalled: up to date"
    assert state(client, dev)["update_state"] == "up_to_date"


def test_app_refusing_a_build_stops_the_offer(client, monkeypatch):
    """The server could not read the key (e.g. v1-only) but the app found it different."""
    dev, phone = pair_phone(client, install="sig-3")
    upload(client, monkeypatch, 70, None)
    assert hb(client, phone, 69)["update"]["version_code"] == 70
    assert hb(client, phone, 69, update_refused=70)["update"] is None
    assert state(client, dev)["update_state"] == "needs_reinstall"
    upload(client, monkeypatch, 71, None)
    assert hb(client, phone, 69)["update"]["version_code"] == 71, "a newer build is offered again"
    audit = client.get("/admin/api/audit", headers=ADMIN).json()["entries"]
    assert any(e["action"] == "device.update_refused" and e["target"] == dev for e in audit)


def test_old_app_without_a_key_still_gets_offers(client, monkeypatch):
    _, phone = pair_phone(client, install="sig-4")
    upload(client, monkeypatch, 80, KEY_A)
    assert hb(client, phone, 79)["update"]["version_code"] == 80


def test_bad_key_format_is_refused(client):
    _, phone = pair_phone(client, install="sig-5")
    r = client.post("/gateway/heartbeat", json={"app_cert": "nothex"}, headers=phone)
    assert r.status_code == 422
