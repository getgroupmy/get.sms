from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    TypeDecorator,
    create_engine,
    event,
    select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from . import crypto
from .config import get_settings


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def iso(t: datetime | None) -> str | None:
    return t.isoformat() + "Z" if t else None


class EncryptedText(TypeDecorator):
    """Text encrypted with the storage key (message bodies, received SMS, webhook secrets)."""

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Any) -> bytes | None:
        return None if value is None else crypto.encrypt(value.encode())

    def process_result_value(self, value: bytes | None, dialect: Any) -> str | None:
        return None if value is None else crypto.decrypt(value).decode()


class Base(DeclarativeBase):
    pass


class ApiClient(Base):
    """An app linked to the gateway (get.ride, a shop, a CRM...): one API key each."""
    __tablename__ = "api_clients"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    key_prefix: Mapped[str] = mapped_column(String(16))
    webhook_url: Mapped[str | None] = mapped_column(String(500))
    webhook_secret: Mapped[str | None] = mapped_column(EncryptedText)
    # Phones that carry this app's SMS, in order of preference; empty = any phone.
    device_ids: Mapped[list] = mapped_column(JSON, default=list)
    receive_inbound: Mapped[bool] = mapped_column(Boolean, default=False)  # gets SMS its phones receive
    sender_name: Mapped[str | None] = mapped_column(String(40))  # {app} in OTP texts
    # Malaysian rules: an SMS from the phones to a +60 number starts with "RM0 <brand>: ".
    brand_name: Mapped[str | None] = mapped_column(String(20))
    daily_limit: Mapped[int | None] = mapped_column(Integer)  # SMS per UTC day; None = no limit
    sms_otp: Mapped[dict | None] = mapped_column(JSON)  # OTP by SMS request settings (app/smsotp.py)
    # How its SMS leave: "phones" (the gateway phones), "bulk360" (the paid Bulk360 route), or
    # "fallback" (phones first, Bulk360 when no phone sends it in time).
    route: Mapped[str] = mapped_column(String(20), default="phones")
    # Send its Bulk360 SMS from this account only ("env" for the .env one); None: any, in order.
    bulk360_account_id: Mapped[str | None] = mapped_column(String(40))
    created_by: Mapped[str | None] = mapped_column(String(60), index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Device(Base):
    """A paired Android phone that sends and receives SMS from its SIM."""
    __tablename__ = "devices"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    install_id: Mapped[str] = mapped_column(String(200))  # the app install's own id
    label: Mapped[str | None] = mapped_column(String(80))
    # Named in the console (or on the pairing code): the name the phone sends no longer changes it.
    label_from_console: Mapped[bool] = mapped_column(Boolean, default=False)
    sim_number: Mapped[str | None] = mapped_column(String(32))
    app_version: Mapped[str | None] = mapped_column(String(40))
    app_build: Mapped[int | None] = mapped_column(Integer)  # the app's versionCode, for in-app updates
    update_requested: Mapped[bool] = mapped_column(Boolean, default=False)  # console: update at next check-in
    app_cert: Mapped[str | None] = mapped_column(String(64))  # SHA-256 of the app's signing certificate
    update_refused_code: Mapped[int | None] = mapped_column(Integer)  # a build the app found signed with another key
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)  # off: online but takes no SMS
    paired_by: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    received_count: Mapped[int] = mapped_column(Integer, default=0)
    # Battery and network as the app last reported them (app/alerts.py), and the battery levels
    # already alerted for in this discharge (cleared once charging).
    status: Mapped[dict | None] = mapped_column(JSON)
    status_at: Mapped[datetime | None] = mapped_column(DateTime)
    battery_alerted: Mapped[list | None] = mapped_column(JSON)


class Pairing(Base):
    """A one-time code the console shows; the phone trades it for a device key."""
    __tablename__ = "pairings"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    label: Mapped[str | None] = mapped_column(String(80))
    created_by: Mapped[str] = mapped_column(String(60))
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)
    device_id: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Message(Base):
    """An SMS to send. queued -> sending (a phone took it) -> sent | failed | expired | cancelled."""
    __tablename__ = "messages"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    client_id: Mapped[str | None] = mapped_column(ForeignKey("api_clients.id", ondelete="SET NULL"), index=True)
    external_ref: Mapped[str | None] = mapped_column(String(200), index=True)
    channel: Mapped[str] = mapped_column(String(30), default="transactional")
    priority: Mapped[int] = mapped_column(Integer, default=5)  # lower goes first; OTP = 0
    to_phone: Mapped[str] = mapped_column(String(32), index=True)
    body: Mapped[str | None] = mapped_column(EncryptedText)  # None once erased (retention)
    segments: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), index=True, default="queued")
    device_id: Mapped[str | None] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"), index=True)
    pin_device_id: Mapped[str | None] = mapped_column(String(40))  # only this phone may send it
    route: Mapped[str] = mapped_column(String(20), default="phones")  # phones | bulk360 | fallback
    brand: Mapped[str | None] = mapped_column(String(20))  # phones send "RM0 <brand>: " to +60 numbers
    provider: Mapped[str | None] = mapped_column(String(20))  # what sent it: "phone" or "bulk360"
    provider_ref: Mapped[str | None] = mapped_column(String(80), index=True)  # Bulk360's reference id
    delivery: Mapped[str | None] = mapped_column(String(20))  # Bulk360 report: delivered, undelivered, sent...
    delivery_error: Mapped[str | None] = mapped_column(String(20))  # the telco's error code, if any
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime)
    operator: Mapped[str | None] = mapped_column(String(20))  # digi, maxis, umobile, celcom...
    bulk360_account: Mapped[str | None] = mapped_column(String(40))  # which Bulk360 account sent it
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[str | None] = mapped_column(String(80))  # "client:<id>" or "admin:<user>"
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    client: Mapped[ApiClient | None] = relationship()
    device: Mapped[Device | None] = relationship()


class Inbound(Base):
    """An SMS a gateway phone (or Bulk360's 2-way number) received."""
    __tablename__ = "inbound"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    device_id: Mapped[str | None] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"), index=True)
    from_phone: Mapped[str] = mapped_column(String(32), index=True)
    body: Mapped[str | None] = mapped_column(EncryptedText)
    received_at: Mapped[datetime] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    client_id: Mapped[str | None] = mapped_column(String(40), index=True)  # an OTP request for this app
    handled: Mapped[str | None] = mapped_column(String(120))  # what get.sms did with it (OTP by SMS)
    provider: Mapped[str | None] = mapped_column(String(20))  # None: a phone; "bulk360": its 2-way number
    to_number: Mapped[str | None] = mapped_column(String(32))  # the number it was sent to, when known
    provider_ref: Mapped[str | None] = mapped_column(String(80), index=True)  # the provider's id (no duplicates)

    device: Mapped[Device | None] = relationship()


class Otp(Base):
    """A one-time code sent by SMS for an app; only a keyed hash of the code is kept."""
    __tablename__ = "otps"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("api_clients.id", ondelete="CASCADE"), index=True)
    to_phone: Mapped[str] = mapped_column(String(32), index=True)
    code_hash: Mapped[str] = mapped_column(String(64), index=True)
    # api: /v1/otp; sms_request: the user texted the keyword; sms_inbound: the user texts the code
    source: Mapped[str] = mapped_column(String(20), default="api")
    message_id: Mapped[str | None] = mapped_column(String(40))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Bulk360Account(Base):
    """A Bulk360 HTTP API connection (APP_KEY and APP_SECRET). Tried in `position` order; an
    account error (no credit, suspended, wrong key, IP not whitelisted) moves on to the next."""
    __tablename__ = "bulk360_accounts"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    app_key: Mapped[str] = mapped_column(String(120))
    app_secret: Mapped[str] = mapped_column(EncryptedText)  # never shown again after it is saved
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Setting(Base):
    """Small values set from the console (e.g. the Bulk360 delivery-report token), encrypted."""
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str | None] = mapped_column(EncryptedText)


class AdminUser(Base):
    """A person who can sign in to the console (password hashed with scrypt)."""
    __tablename__ = "admin_users"
    username: Mapped[str] = mapped_column(String(60), primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20), default="operator")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)


class AuditLog(Base):
    """Who did what. Each row carries a hash of the one before, so an edited trail shows."""
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(80))
    action: Mapped[str] = mapped_column(String(60))
    target: Mapped[str | None] = mapped_column(String(60))
    detail: Mapped[str | None] = mapped_column(Text)
    row_hash: Mapped[str | None] = mapped_column(String(64))


_engine = None
_Session: sessionmaker[Session] | None = None


def init_db() -> None:
    global _engine, _Session
    s = get_settings()
    s.data_dir.mkdir(parents=True, exist_ok=True)
    url = s.db_url
    kwargs: dict[str, Any] = {}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    _engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):

        @event.listens_for(_engine, "connect")
        def _pragmas(conn, _):  # noqa: ANN001
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    Base.metadata.create_all(_engine)
    _migrate(_engine)
    _Session = sessionmaker(_engine, expire_on_commit=False)


# Columns added after a database was first made (create_all only makes missing tables).
_ADDED_COLUMNS = {
    "devices": {"app_build": "INTEGER", "update_requested": "BOOLEAN NOT NULL DEFAULT 0",
                "label_from_console": "BOOLEAN NOT NULL DEFAULT 0", "app_cert": "VARCHAR(64)",
                "update_refused_code": "INTEGER", "status": "JSON", "status_at": "DATETIME",
                "battery_alerted": "JSON"},
    "api_clients": {"sms_otp": "JSON", "route": "VARCHAR(20) NOT NULL DEFAULT 'phones'",
                    "bulk360_account_id": "VARCHAR(40)", "brand_name": "VARCHAR(20)"},
    "messages": {"route": "VARCHAR(20) NOT NULL DEFAULT 'phones'", "provider": "VARCHAR(20)",
                 "provider_ref": "VARCHAR(80)", "delivery": "VARCHAR(20)", "delivery_error": "VARCHAR(20)",
                 "delivered_at": "DATETIME", "operator": "VARCHAR(20)", "bulk360_account": "VARCHAR(40)",
                 "brand": "VARCHAR(20)"},
    "otps": {"source": "VARCHAR(20) NOT NULL DEFAULT 'api'"},
    "inbound": {"client_id": "VARCHAR(40)", "handled": "VARCHAR(120)", "provider": "VARCHAR(20)",
                "to_number": "VARCHAR(32)", "provider_ref": "VARCHAR(80)"},
}


def _migrate(engine) -> None:  # noqa: ANN001
    from sqlalchemy import inspect, text
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, cols in _ADDED_COLUMNS.items():
            have = {c["name"] for c in insp.get_columns(table)}
            for name, ddl in cols.items():
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                    if (table, name) == ("messages", "provider_ref"):
                        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_messages_provider_ref "
                                          "ON messages (provider_ref)"))
                    if (table, name) == ("devices", "label_from_console"):
                        # A phone already named (not the pairing placeholder) keeps its name.
                        conn.execute(text("UPDATE devices SET label_from_console = 1 "
                                          "WHERE label IS NOT NULL AND label <> 'Gateway phone'"))


def after_commit(db: Session, fn) -> None:  # noqa: ANN001
    """Run fn once db commits (webhooks: an app told "sent" must find it sent)."""
    db.info.setdefault("after_commit", []).append(fn)


@event.listens_for(Session, "after_commit")
def _run_after_commit(db: Session) -> None:
    for fn in db.info.pop("after_commit", []):
        try:
            fn()
        except Exception:  # noqa: BLE001
            import logging
            logging.getLogger("getsms.db").exception("after-commit task failed")


@event.listens_for(Session, "after_rollback")
def _drop_after_commit(db: Session) -> None:
    db.info.pop("after_commit", None)


@contextmanager
def session_scope() -> Iterator[Session]:
    assert _Session is not None, "init_db() not called"
    db = _Session()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_db() -> Iterator[Session]:
    with session_scope() as db:
        yield db


_audit_lock = threading.Lock()


def _row_digest(prev: str, at: datetime, actor: str, action: str, target: str | None, detail: str | None) -> str:
    raw = "|".join([prev, at.isoformat(), actor, action, target or "", detail or ""])
    return hashlib.sha256(raw.encode()).hexdigest()


def _write_audit(actor: str, action: str, target: str | None, detail: str | None) -> None:
    # Its own transaction, one at a time: each row hashes the one committed before it.
    with _audit_lock, session_scope() as db:
        prev = db.scalar(select(AuditLog.row_hash).where(AuditLog.row_hash.is_not(None))
                         .order_by(AuditLog.id.desc()).limit(1)) or "genesis"
        at = utcnow()
        db.add(AuditLog(at=at, actor=actor, action=action, target=target, detail=detail,
                        row_hash=_row_digest(prev, at, actor, action, target, detail)))


def audit(db: Session | None, actor: str, action: str, target: str | None = None, detail: str | None = None) -> None:
    """Recorded once db commits (an undone change leaves no trace). With db=None, recorded now:
    for refusals (a wrong password, a wrong pairing code), whose request is then rolled back."""
    if db is None:
        _write_audit(actor, action, target, detail)
    else:
        after_commit(db, lambda: _write_audit(actor, action, target, detail))


def verify_audit_chain(db: Session) -> dict:
    prev = "genesis"
    n = 0
    for row in db.scalars(select(AuditLog).order_by(AuditLog.id)):
        if row.row_hash is None:
            continue
        if _row_digest(prev, row.at, row.actor, row.action, row.target, row.detail) != row.row_hash:
            return {"ok": False, "rows": n, "broken_at": row.id}
        prev = row.row_hash
        n += 1
    return {"ok": True, "rows": n}
