import base64
import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="getsms-test-")
os.environ.update({
    "SMS_ADMIN_TOKEN": "test-admin-token-0123456789abcdef",
    "SMS_STORAGE_KEY": base64.b64encode(b"k" * 32).decode(),
    "SMS_DATA_DIR": _tmp,
    "SMS_DEFAULT_COUNTRY_CODE": "60",
    "SMS_OTP_RESEND_SECONDS": "0",
})

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ADMIN = {"X-Admin-Token": os.environ["SMS_ADMIN_TOKEN"]}


@pytest.fixture(scope="session")
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


def pair_phone(client, label="Office phone", install="install-1"):
    code = client.post("/admin/api/devices/pair-code", json={"label": label}, headers=ADMIN).json()["code"]
    r = client.post("/gateway/pair", json={"code": code, "device_id": install, "sim_number": "+60111111111",
                                           "app_version": "1.0.0"})
    assert r.status_code == 200, r.text
    return r.json()["device"], {"X-Device-Key": r.json()["key"]}


def new_app(client, **kw):
    r = client.post("/admin/api/clients", json={"name": "get.ride", "brand_name": "GET.ride", **kw}, headers=ADMIN)
    assert r.status_code == 201, r.text
    return r.json(), {"X-API-Key": r.json()["api_key"]}
