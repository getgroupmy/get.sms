"""Battery and network from the phones, battery alerts and the hourly report (app/alerts.py)."""
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app import alerts, service
from app.db import Message, session_scope
from tests.conftest import ADMIN, new_app, pair_phone

ALERT_TO = "+60123000900"


def _alerts_sent(channel="alert"):
    with session_scope() as db:
        return [m.body for m in db.scalars(select(Message).where(Message.channel == channel)
                                           .order_by(Message.created_at))]


def _beat(client, phone, **status):
    r = client.post("/gateway/heartbeat", json={"status": status}, headers=phone)
    assert r.status_code == 200, r.text


def test_phone_status_shows_in_the_console(client):
    dev, phone = pair_phone(client, label="S25", install="status-1")
    _beat(client, phone, battery=82, charging=True, operator="Maxis", network_type="5G", signal_level=3,
          signal_dbm=-95, internet="wifi", unknown_field="ignored")
    d = next(x for x in client.get("/admin/api/devices", headers=ADMIN).json()["devices"] if x["id"] == dev)
    assert d["status"] == {"battery": 82, "charging": True, "operator": "Maxis", "network_type": "5G",
                           "signal_level": 3, "signal_dbm": -95, "internet": "wifi"}
    assert d["status_at"]
    # An older app sends no status: what was known stays.
    assert client.post("/gateway/heartbeat", json={}, headers=phone).status_code == 200
    d = next(x for x in client.get("/admin/api/devices", headers=ADMIN).json()["devices"] if x["id"] == dev)
    assert d["status"]["battery"] == 82


def test_settings_are_checked(client):
    put = lambda **b: client.put("/admin/api/alerts", json=b, headers=ADMIN)  # noqa: E731
    r = put(numbers=["0123000900"], battery_on=True, battery_levels=[20])
    assert r.status_code == 422 and "brand" in r.json()["detail"]
    assert put(numbers=["0123000900"], brand="GET", battery_levels=[120]).status_code == 422
    assert put(numbers=["not a number"], brand="GET").status_code == 422
    assert put(battery_on=True, numbers=[], brand="GET").status_code == 422
    r = put(numbers=["0123000900", "+60123000900", ""], brand="GET", battery_on=False, battery_levels=[10, 50, 20])
    assert r.status_code == 200
    assert r.json()["numbers"] == [ALERT_TO] and r.json()["battery_levels"] == [50, 20, 10]
    assert client.get("/admin/api/alerts", headers=ADMIN).json()["timezone"] == "Asia/Kuala_Lumpur"


def test_battery_alerts_once_per_level_until_charged(client):
    pair_phone(client, install="bat-sender")  # a phone online, to send the alerts
    dev, phone = pair_phone(client, label="A16 5G", install="bat-1")
    client.put("/admin/api/alerts", json={"numbers": [ALERT_TO], "brand": "GET", "battery_on": True,
                                          "battery_levels": [50, 20]}, headers=ADMIN)
    before = len(_alerts_sent())
    _beat(client, phone, battery=60, charging=False)
    assert len(_alerts_sent()) == before
    _beat(client, phone, battery=45, charging=False, operator="CelcomDigi", network_type="4G", signal_level=2)
    sent = _alerts_sent()[before:]
    assert len(sent) == 1
    assert sent[0].startswith("get.sms alert: A16 5G battery is 45% (at or below 50%)")
    assert "CelcomDigi 4G, signal 2/4" in sent[0]
    _beat(client, phone, battery=44, charging=False)
    assert len(_alerts_sent()) == before + 1  # 50 % already told
    _beat(client, phone, battery=18, charging=False)
    assert len(_alerts_sent()) == before + 2 and "(at or below 20%)" in _alerts_sent()[-1]
    _beat(client, phone, battery=18, charging=True)  # plugged in: armed again, nothing sent
    assert len(_alerts_sent()) == before + 2
    _beat(client, phone, battery=17, charging=False)  # unplugged too soon
    assert len(_alerts_sent()) == before + 3 and "(at or below 20%)" in _alerts_sent()[-1]
    with session_scope() as db:  # the phones send it as "RM0 GET: …" to the Malaysian number
        m = db.scalars(select(Message).where(Message.channel == "alert").order_by(Message.created_at.desc())).first()
        assert m.to_phone == ALERT_TO and service.phone_text(m).startswith("RM0 GET: get.sms alert:")
    client.put("/admin/api/alerts", json={"battery_on": False}, headers=ADMIN)
    _beat(client, phone, battery=5, charging=False)
    assert len(_alerts_sent()) == before + 3


def _sent(db, *, at, channel="otp", device=None, provider=None, status="sent"):
    m = service.enqueue(db, client=None, actor="test", to="+6591234567", body="x", channel=channel)
    m.status, m.sent_at, m.finished_at, m.device_id, m.provider = status, at, at, device, provider
    if status == "failed":
        m.sent_at = None


def test_hourly_report(client):
    dev, _ = pair_phone(client, label="Samsung S25Ultra", install="report-1")
    client.put("/admin/api/alerts", json={"numbers": [ALERT_TO], "brand": "GET", "report_on": True},
               headers=ADMIN)
    # 20:00:30 in Kuala Lumpur on 3 Mar 2027: the report is for 19:00-20:00 (11:00-12:00 UTC).
    now = datetime(2027, 3, 3, 12, 0, 30, tzinfo=UTC)
    hour = datetime(2027, 3, 3, 11, 30)
    with session_scope() as db:
        _sent(db, at=datetime(2027, 3, 3, 10, 59), channel="alert", device=dev)  # its own: not counted
    before = len(_alerts_sent("report"))
    assert alerts.tick(now - timedelta(hours=1)) is False  # 18:00-19:00 had only its own SMS: no report
    with session_scope() as db:
        _sent(db, at=hour, channel="otp", device=dev)
        _sent(db, at=hour, channel="otp", provider="bulk360")
        _sent(db, at=hour, channel="transactional", device=dev)
        _sent(db, at=hour, channel="otp", device=dev, status="failed")
        _sent(db, at=datetime(2027, 3, 3, 1, 0), channel="otp", device=dev)  # 09:00 local: today
        _sent(db, at=datetime(2027, 3, 1, 1, 0), channel="marketing", device=dev)  # this month
        _sent(db, at=datetime(2027, 2, 27, 1, 0), channel="otp", device=dev)  # last month: left out
    assert alerts.tick(now) is True
    text = _alerts_sent("report")[-1]
    assert text.splitlines() == [
        "get.sms report 19:00-20:00 3 Mar",
        "Sent hour/today/month",
        "All: 3/4/5",
        "otp: 2/3/3",
        "transactional: 1/1/1",
        "marketing: 0/0/1",
        "Samsung S25Ultra: 2/3/4",
        "Bulk360: 1/1/1",
        "Failed hour/today: 1/1",
    ]
    assert len(_alerts_sent("report")) == before + 1
    assert alerts.tick(now + timedelta(minutes=2)) is False  # once per hour
    client.put("/admin/api/alerts", json={"report_on": False}, headers=ADMIN)


def test_send_now_and_preview(client):
    pair_phone(client, install="now-1")
    client.put("/admin/api/alerts", json={"numbers": [ALERT_TO, "+6591234500"], "brand": "GET"}, headers=ADMIN)
    assert client.get("/admin/api/alerts/report", headers=ADMIN).json()["text"].startswith("get.sms report ")
    r = client.post("/admin/api/alerts/send", params={"what": "test"}, headers=ADMIN)
    assert r.status_code == 200 and r.json() == {"queued": 2}
    assert _alerts_sent()[-1].startswith("get.sms test:")
    assert client.post("/admin/api/alerts/send", params={"what": "report"}, headers=ADMIN).json() == {"queued": 2}


def test_developers_cannot_change_alerts(client):
    _, key = new_app(client)
    assert client.put("/admin/api/alerts", json={"report_on": True}, headers=key).status_code in (401, 403)
