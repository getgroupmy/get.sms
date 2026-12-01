"""The Gateway app download: /app page, QR, upload (owners only), serving the APK."""
import io
import zipfile

from tests.conftest import ADMIN


def fake_apk(version_code: int = 5, package: str = "my.getgroup.getsms_gateway") -> bytes:
    from tests.axml import manifest
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("AndroidManifest.xml", manifest(package, version_code, f"1.1.{version_code}"))
        z.writestr("classes.dex", b"dex\n035\x00")
    return buf.getvalue()


def test_page_without_an_apk_says_so(client):
    client.delete("/admin/api/apk", headers=ADMIN)
    r = client.get("/app")
    assert r.status_code == 200 and "<svg" in r.text and "not available here yet" in r.text
    assert "{{" not in r.text, "every placeholder is filled"
    assert client.get("/app/getsms-gateway.apk").status_code == 404
    qr = client.get("/app/qr.svg")
    assert qr.headers["content-type"].startswith("image/svg+xml") and 'xmlns="http://www.w3.org/2000/svg"' in qr.text


def test_upload_then_download(client):
    data = fake_apk()
    r = client.put("/admin/api/apk", content=data, headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["apk"]["size"] == len(data) and r.json()["page_url"].endswith("/app")
    got = client.get("/app/getsms-gateway.apk")
    assert got.content == data and got.headers["content-type"] == "application/vnd.android.package-archive"
    assert 'download="getsms-gateway.apk"' in got.headers["content-disposition"].replace("filename", 'download')
    page = client.get("/app").text
    assert "Download the app" in page and "/app/getsms-gateway.apk" in page


def test_not_an_apk_is_refused(client):
    assert client.put("/admin/api/apk", content=b"hello", headers=ADMIN).status_code == 422
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("readme.txt", "no")
    assert client.put("/admin/api/apk", content=buf.getvalue(), headers=ADMIN).status_code == 422


def test_only_owners_upload(client):
    client.post("/admin/api/users", json={"username": "ops2", "password": "long-password-3", "role": "operator"},
                headers=ADMIN)
    client.post("/admin/session/login", json={"username": "ops2", "password": "long-password-3"})
    assert client.get("/admin/api/apk").status_code == 200, "operators see it, to show phones the QR"
    assert client.put("/admin/api/apk", content=fake_apk()).status_code == 403
    assert client.delete("/admin/api/apk").status_code == 403
    client.post("/admin/session/logout")
    client.cookies.clear()


def test_fetch_when_not_published_explains(client, monkeypatch):
    import httpx

    from app import apk

    def fake_stream(*a, **k):
        class R:
            status_code = 404

            def __enter__(self):
                return self

            def __exit__(self, *e):
                return False
        return R()
    monkeypatch.setattr(httpx, "stream", fake_stream)
    r = client.post("/admin/api/apk/fetch", headers=ADMIN)
    assert r.status_code == 409 and "not published there yet" in r.json()["detail"]
    assert apk.FILENAME == "getsms-gateway.apk"


def test_upload_reads_the_version_and_refuses_another_app(client):
    r = client.put("/admin/api/apk", content=fake_apk(7), headers=ADMIN)
    assert r.json()["apk"]["version_code"] == 7 and r.json()["apk"]["version_name"] == "1.1.7"
    other = client.put("/admin/api/apk", content=fake_apk(8, package="com.example.other"), headers=ADMIN)
    assert other.status_code == 422 and "not the get.sms Gateway" in other.json()["detail"]
