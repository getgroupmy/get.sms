"""In-app updates: the heartbeat tells a phone about a newer Gateway app on /app."""
from tests.conftest import ADMIN, pair_phone
from tests.test_apk import fake_apk


def hb(client, phone, build):
    return client.post("/gateway/heartbeat", json={"app_version": "1.1.0", "app_build": build}, headers=phone).json()


def test_newer_app_is_offered_then_not(client):
    dev, phone = pair_phone(client, install="upd-1")
    client.put("/admin/api/apk", content=fake_apk(20), headers=ADMIN)
    u = hb(client, phone, 19)["update"]
    assert u["version_code"] == 20 and u["url"].endswith("/app/getsms-gateway.apk") and len(u["sha256"]) == 64
    assert u["install"] == "auto"
    assert hb(client, phone, 20)["update"] is None, "same build: nothing to do"
    assert hb(client, phone, 21)["update"] is None, "never a downgrade"
    d = next(x for x in client.get("/admin/api/devices", headers=ADMIN).json()["devices"] if x["id"] == dev)
    assert d["app_build"] == 21 and d["update_available"] is False


def test_console_asks_a_phone_to_update_now(client, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "app_auto_update", False)
    dev, phone = pair_phone(client, install="upd-2")
    client.put("/admin/api/apk", content=fake_apk(30), headers=ADMIN)
    assert hb(client, phone, 29)["update"]["install"] == "manual"
    r = client.post(f"/admin/api/devices/{dev}/update", headers=ADMIN)
    assert r.status_code == 200 and r.json()["update_requested"] is True
    assert hb(client, phone, 29)["update"]["install"] == "now"
    hb(client, phone, 30)  # updated: the request is done
    d = next(x for x in client.get("/admin/api/devices", headers=ADMIN).json()["devices"] if x["id"] == dev)
    assert d["update_requested"] is False
    assert client.post(f"/admin/api/devices/{dev}/update", headers=ADMIN).status_code == 409


def test_old_app_without_a_build_number_still_gets_the_offer(client):
    _, phone = pair_phone(client, install="upd-3")
    client.put("/admin/api/apk", content=fake_apk(40), headers=ADMIN)
    r = client.post("/gateway/heartbeat", json={"app_version": "1.0.0"}, headers=phone).json()
    assert r["update"]["version_code"] == 40, "harmless for an app that ignores it"


def test_manifest_reader_matches_the_writer():
    from app.apkinfo import manifest_info
    from tests.axml import manifest
    assert manifest_info(manifest("my.getgroup.getsms_gateway", 123, "2.0.0")) == {
        "version_code": 123, "version_name": "2.0.0", "package": "my.getgroup.getsms_gateway"}
