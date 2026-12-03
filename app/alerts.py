"""Phone alerts and the hourly SMS report, sent by SMS to the numbers set in the console.

- Battery: when a phone that is not charging falls to a level set in the console (e.g. 50, 20,
  10 %), one SMS goes to every alert number. Each level alerts once per discharge; charging, or
  the battery climbing 5 points above it, arms it again.
- Hourly report: just after each hour, if any SMS went out (sent or failed) in that hour, the
  counts of SMS sent in the hour, today and this month go to the same numbers: overall, by
  channel and by phone (Bulk360 as one).

These SMS go out like any other (phones, or "Phones, then Bulk360" when Bulk360 is set up), on
channels "alert" and "report", which are left out of the report's own counts. To Malaysian
numbers they start "RM0 <brand>: " like every SMS from the phones.
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from . import phones, service
from .config import get_settings
from .db import Device, Message, Setting, audit, session_scope, utcnow

log = logging.getLogger("getsms.alerts")
KEY, LAST_REPORT = "alerts", "alerts_report_last_hour"
OWN_CHANNELS = ("alert", "report")  # what this module sends: never counted, never a reason to report
REARM_POINTS = 5
MAX_NUMBERS, MAX_LEVELS = 10, 10
DEFAULTS: dict = {"numbers": [], "brand": None, "battery_on": False, "battery_levels": [20],
                  "report_on": False}


class AlertsError(ValueError):
    pass


# --- settings ----------------------------------------------------------------------------------
def get(db: Session) -> dict:
    row = db.get(Setting, KEY)
    try:
        saved = json.loads(row.value) if row and row.value else {}
    except ValueError:
        saved = {}
    return DEFAULTS | {k: v for k, v in saved.items() if k in DEFAULTS}


def clean(changes: dict, current: dict) -> dict:
    """The settings after [changes], checked; AlertsError says what is wrong."""
    out = dict(current)
    if "numbers" in changes:
        nums: list[str] = []
        for raw in changes["numbers"] or []:
            if not str(raw).strip():
                continue
            try:
                n = phones.normalize(str(raw), get_settings().default_country_code)
            except phones.BadNumber as exc:
                raise AlertsError(f"numbers: {raw}: {exc}") from exc
            if n not in nums:
                nums.append(n)
        if len(nums) > MAX_NUMBERS:
            raise AlertsError(f"numbers: at most {MAX_NUMBERS}")
        out["numbers"] = nums
    if "battery_levels" in changes:
        levels = set()
        for v in changes["battery_levels"] or []:
            try:
                n = int(v)
            except (TypeError, ValueError) as exc:
                raise AlertsError(f"battery_levels: {v} is not a number") from exc
            if not 1 <= n <= 99:
                raise AlertsError("battery_levels: each from 1 to 99 %")
            levels.add(n)
        if len(levels) > MAX_LEVELS:
            raise AlertsError(f"battery_levels: at most {MAX_LEVELS}")
        out["battery_levels"] = sorted(levels, reverse=True)
    if "brand" in changes:
        try:
            out["brand"] = phones.clean_brand(changes["brand"])
        except ValueError as exc:
            raise AlertsError(f"brand: {exc}") from exc
    for k in ("battery_on", "report_on"):
        if k in changes and changes[k] is not None:
            out[k] = bool(changes[k])
    if out["battery_on"] and not out["battery_levels"]:
        raise AlertsError("battery_levels: give at least one level, or switch battery alerts off")
    if (out["battery_on"] or out["report_on"]) and not out["numbers"]:
        raise AlertsError("numbers: give at least one number to send to")
    if any(phones.needs_brand(n) for n in out["numbers"]) and not out["brand"]:
        raise AlertsError("brand: SMS to Malaysian numbers start with RM0 and a brand name")
    return out


def save(db: Session, changes: dict, actor: str) -> dict:
    new = clean(changes, get(db))
    row = db.get(Setting, KEY) or Setting(key=KEY)
    row.value = json.dumps(new)
    db.add(row)
    audit(db, actor, "alerts.changed", detail=", ".join(sorted(changes))[:200])
    return new


def send(db: Session, cfg: dict, text: str, channel: str) -> int:
    """Queues [text] to every alert number; how many were queued."""
    from . import bulk360
    route = "fallback" if bulk360.enabled() else "phones"
    n = 0
    for to in cfg["numbers"]:
        try:
            service.enqueue(db, client=None, actor="system", to=to, body=text, channel=channel, priority=0,
                            route=route, brand=cfg["brand"], ttl_minutes=60)
            n += 1
        except service.QueueError as exc:
            log.warning("could not queue the %s to %s: %s", channel, phones.mask(to), exc)
    return n


# --- battery -----------------------------------------------------------------------------------
def network_text(st: dict) -> str:
    """e.g. "Maxis 5G, signal 3/4 (-95 dBm), internet by Wi-Fi"."""
    parts = []
    net = " ".join(x for x in (st.get("operator"), st.get("network_type")) if x)
    if net:
        parts.append(net)
    if st.get("signal_level") is not None:
        dbm = f" ({st['signal_dbm']} dBm)" if st.get("signal_dbm") is not None else ""
        parts.append(f"signal {st['signal_level']}/4{dbm}")
    if st.get("internet"):
        parts.append("internet by " + {"wifi": "Wi-Fi", "mobile": "mobile data"}.get(st["internet"], st["internet"]))
    return ", ".join(parts)


def phone_status(db: Session, d: Device, status: dict) -> None:
    """A heartbeat's battery and network: kept for the console, then the battery alert."""
    d.status, d.status_at = status or None, utcnow()
    battery = status.get("battery")
    if battery is None:
        return
    charging = bool(status.get("charging"))
    done = {lv for lv in (d.battery_alerted or []) if not charging and battery < lv + REARM_POINTS}
    cfg = get(db)
    if cfg["battery_on"] and cfg["numbers"] and not charging:
        crossed = [lv for lv in cfg["battery_levels"] if battery <= lv and lv not in done]
        if crossed:
            low = min(crossed)
            net = network_text(status)
            text = (f"get.sms alert: {d.label or d.id} battery is {battery}% (at or below {low}%) and not "
                    f"charging.{' ' + net + '.' if net else ''} Plug it in to keep sending SMS.")
            send(db, cfg, text, "alert")
            audit(db, "system", "alerts.battery", d.id, f"{battery}% <= {low}%")
            done |= set(crossed)
    d.battery_alerted = sorted(done) or None


# --- hourly report -----------------------------------------------------------------------------
def _zone():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(get_settings().timezone)
    except Exception:  # noqa: BLE001 - no tz database: Malaysian time
        from datetime import timezone
        return timezone(timedelta(hours=8))


def _utc(local: datetime) -> datetime:
    return local.astimezone(UTC).replace(tzinfo=None)


def report_text(db: Session, start: datetime, end: datetime, title: str | None = None) -> str | None:
    """The report for [start, end) (zone-aware local times); None when no SMS went out in it."""
    s, e = _utc(start), _utc(end)
    day, month = _utc(start.replace(hour=0)), _utc(start.replace(day=1, hour=0))
    own = Message.channel.notin_(OWN_CHANNELS)
    out_in_hour = db.scalar(select(func.count()).select_from(Message).where(
        own, Message.status.in_(("sent", "failed")), Message.finished_at >= s, Message.finished_at < e)) or 0
    if not out_in_hour:
        return None
    sent = (Message.status == "sent") & own & (Message.sent_at >= month) & (Message.sent_at < e)

    def windows(*key):  # noqa: ANN202
        cols = [func.sum(case((Message.sent_at >= w, 1), else_=0)) for w in (s, day, month)]
        return db.execute(select(*key, *cols).where(sent).group_by(*key)).all()

    def line(name: str, h: int, d: int, m: int) -> str:
        return f"{name}: {h}/{d}/{m}"

    total = [0, 0, 0]
    by_channel = []
    for ch, h, d, m in windows(Message.channel):
        total = [total[0] + (h or 0), total[1] + (d or 0), total[2] + (m or 0)]
        by_channel.append(((m or 0), line(ch or "?", h or 0, d or 0, m or 0)))
    labels = {d.id: (d.label or d.id)[:16] for d in db.scalars(select(Device))}
    by_phone: dict[str, list[int]] = {}
    for provider, dev, h, d, m in windows(Message.provider, Message.device_id):
        name = "Bulk360" if provider == "bulk360" else labels.get(dev or "", dev or "?")
        acc = by_phone.setdefault(name, [0, 0, 0])
        for i, v in enumerate((h, d, m)):
            acc[i] += v or 0
    failed = db.execute(select(
        func.sum(case((Message.finished_at >= s, 1), else_=0)), func.count()).where(
        own, Message.status == "failed", Message.finished_at >= day, Message.finished_at < e)).one()
    head = title or f"get.sms report {start:%H:%M}-{end:%H:%M} {start:%-d %b}"
    rows = [head, "Sent hour/today/month", line("All", *total)]
    rows += [t for _, t in sorted(by_channel, reverse=True)]
    rows += [line(n, *v) for n, v in sorted(by_phone.items(), key=lambda kv: -kv[1][2])]
    if failed[1]:
        rows.append(f"Failed hour/today: {failed[0] or 0}/{failed[1]}")
    return "\n".join(rows)


def tick(now: datetime | None = None) -> bool:
    """Called every 30 s: sends the report for the hour that just ended, once. True if it sent one."""
    local = (now or datetime.now(UTC)).astimezone(_zone())
    end = local.replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=1)
    key = start.strftime("%Y-%m-%dT%H")
    with session_scope() as db:
        cfg = get(db)
        if not (cfg["report_on"] and cfg["numbers"]):
            return False
        row = db.get(Setting, LAST_REPORT)
        if row is not None and row.value == key:
            return False
        db.merge(Setting(key=LAST_REPORT, value=key))
        text = report_text(db, start, end)
        if text is None:
            return False
        send(db, cfg, text, "report")
        audit(db, "system", "alerts.report", detail=key)
        return True


def report_now(db: Session) -> str:
    """This hour so far, for the console's preview and "Send it now"."""
    local = datetime.now(UTC).astimezone(_zone())
    start = local.replace(minute=0, second=0, microsecond=0)
    return report_text(db, start, local, f"get.sms report {start:%H:%M}-{local:%H:%M} {start:%-d %b} (so far)") \
        or f"get.sms report {start:%H:%M}-{local:%H:%M} {start:%-d %b}: no SMS out this hour yet."
