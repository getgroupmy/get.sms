"""Malaysian rules: SMS from the phones to +60 numbers start with "RM0 <brand>: "."""
from app import phones
from tests.conftest import ADMIN, new_app, pair_phone


def _claim(client, phone, mid):
    return next(j["body"] for j in client.post("/gateway/claim", json={"limit": 50}, headers=phone).json()
                if j["id"] == mid)


def test_app_without_brand_cannot_send_to_malaysia_by_phone(client):
    pair_phone(client, install="brand-1")
    _, key = new_app(client, brand_name="")
    r = client.post("/v1/messages", json={"to": "0123000200", "body": "Hi"}, headers=key)
    assert r.status_code == 422 and "brand name" in r.json()["detail"]
    # Other countries need no brand, and get none.
    r = client.post("/v1/messages", json={"to": "+6591234567", "body": "Hi"}, headers=key)
    assert r.status_code == 202


def test_brand_set_in_console_goes_in_front(client):
    _, phone = pair_phone(client, install="brand-2")
    app, key = new_app(client, brand_name="")
    app = app["id"]
    r = client.patch(f"/admin/api/clients/{app}", json={"brand_name": "  GET.food "}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["brand_name"] == "GET.food"
    m = client.post("/v1/messages", json={"to": "0123000201", "body": "Order on the way"}, headers=key).json()
    assert m["segments"] == 1
    assert _claim(client, phone, m["id"]) == "RM0 GET.food: Order on the way"
    sg = client.post("/v1/messages", json={"to": "+6591234568", "body": "Order on the way"}, headers=key).json()
    assert _claim(client, phone, sg["id"]) == "Order on the way"


def test_text_already_branded_is_not_branded_twice(client):
    _, phone = pair_phone(client, install="brand-3")
    _, key = new_app(client)
    m = client.post("/v1/messages", json={"to": "0123000202", "body": "RM0 GET.ride: Hi"}, headers=key).json()
    assert _claim(client, phone, m["id"]) == "RM0 GET.ride: Hi"


def test_prefix_counts_towards_segments(client):
    _, key = new_app(client)
    body = "x" * 150  # 150 + "RM0 GET.ride: " (14) > 160
    m = client.post("/v1/messages", json={"to": "0123000203", "body": body}, headers=key).json()
    assert m["segments"] == 2


def test_bad_brand_names_are_refused(client):
    app = new_app(client)[0]["id"]
    for bad in ("x" * 21, "GET#ride", "GET:ride"):
        r = client.patch(f"/admin/api/clients/{app}", json={"brand_name": bad}, headers=ADMIN)
        assert r.status_code == 422, bad
    r = client.patch(f"/admin/api/clients/{app}", json={"brand_name": ""}, headers=ADMIN)
    assert r.json()["brand_name"] is None


def test_branded_helper():
    assert phones.branded("+60123", "GET", "Hi") == "RM0 GET: Hi"
    assert phones.branded("+60123", "GET", "rm0 other: Hi") == "rm0 other: Hi"
    assert phones.branded("+65123", "GET", "Hi") == "Hi"
    assert phones.branded("+60123", None, "Hi") == "Hi"
