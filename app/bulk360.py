"""Bulk360 (sms.360.my): a paid route besides the gateway phones.

An SMS goes this way when its route is "bulk360", or when its route is "fallback" and no phone
sends it: none of the app's phones is online, nobody took it within fallback_after_seconds, or
the phones used up their tries. Phones never take an SMS whose route is "bulk360".

- Accounts: any number of Bulk360 HTTP API connections (APP_KEY + APP_SECRET), added in the
  console (Bulk360 tab), plus the one in .env (SMS_BULK360_KEY/SECRET) if set, listed first.
  They are tried in order; an account error (no credit, suspended, wrong key, IP not
  whitelisted) moves the same SMS on to the next account at once. An app can be pinned to one.
- Sending: Bulk360's HTTP API v3.0 (POST send.php with user=APP_KEY, pass=APP_SECRET). Their 200
  only means "accepted": the SMS is then "sent" here, with Bulk360's reference id.
- Delivery: Bulk360 calls {public_url}/bulk360/dn/{SMS_BULK360_DN_TOKEN} with DELIVERED or
  UNDELIVERED (and SENT along the way). That fills the message's `delivery` and sends the app a
  message.delivered / message.undelivered webhook. A later SENT never undoes DELIVERED.
- Bulk360 only accepts calls from whitelisted IPs, so the server's outgoing IP must be on their
  Configurations > Whitelist IPs list (otherwise every send fails with 403).
- For Malaysian numbers Bulk360 puts "RM0 " in front of the text (4 of the 160 characters).
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import timedelta
from typing import NamedTuple

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import service, webhooks
from .config import get_settings
from .db import ApiClient, Bulk360Account, Device, Message, Setting, iso, session_scope, utcnow

log = logging.getLogger("getsms.bulk360")
_wake = threading.Event()
_send_lock = threading.Lock()  # one round at a time (the background loop and tests)

RETRY_SECONDS = 30  # a try that failed for a passing reason (network, Bulk360 500) is retried after this
STUCK_MINUTES = 5  # handed to Bulk360 with no answer recorded (get.sms stopped mid-call)
ROUND_LIMIT = 50
# Bulk360's answers that will not change by trying again.
PERMANENT = {400, 401, 402, 403, 405, 406, 407, 412, 413}
# ...of which these are about the account, not the message: another account may send it.
ACCOUNT_ERRORS = {401, 402, 403, 412, 413}
CODE_HELP = {
    401: "wrong SMS_BULK360_KEY or SMS_BULK360_SECRET",
    402: "the Bulk360 account is out of credit",
    403: "Bulk360's HTTP API is off, or this server's public IPv4 address is not on its whitelist "
         "(Configurations > Whitelist IPs; find it with: curl -4 ifconfig.me)",
    406: "Bulk360 has not approved this message content",
    407: "Bulk360 found banned content and suspended the account",
    412: "the Bulk360 account is suspended, terminated or not activated",
    413: "the Bulk360 account is under observation, with limited features",
}

# What the console shows, per account: the last balance Bulk360 gave and the last account error.
# Kept in memory: a send or a balance check fills it again after a restart.
stats: dict[str, dict] = {}
ENV_ID = "env"


class Result(NamedTuple):
    ok: bool
    ref: str | None = None
    error: str | None = None
    permanent: bool = False
    account_error: bool = False  # this account cannot send now; another one may


class Account(NamedTuple):
    id: str
    name: str
    key: str
    secret: str
    enabled: bool = True
    source: str = "console"  # or ".env"


def _stat(acct_id: str) -> dict:
    return stats.setdefault(acct_id, {"balance": None, "currency": None, "at": None, "error": None,
                                      "error_at": None, "sent": 0, "used_at": None})


def accounts(db: Session, enabled_only: bool = True) -> list[Account]:
    """The .env account first (if set and not also added in the console), then the console's, in order."""
    s = get_settings()
    rows = list(db.scalars(select(Bulk360Account).order_by(Bulk360Account.position, Bulk360Account.created_at)))
    out: list[Account] = []
    key, secret = s.bulk360_key.strip(), s.bulk360_secret.strip()
    if key and secret and all(r.app_key != key for r in rows):
        out.append(Account(ENV_ID, "From .env", key, secret, True, ".env"))
    out += [Account(r.id, r.name, r.app_key, r.app_secret, r.enabled) for r in rows]
    return [a for a in out if a.enabled] if enabled_only else out


def enabled() -> bool:
    """Whether any Bulk360 account can send (the route can be chosen)."""
    s = get_settings()
    if s.bulk360_key.strip() and s.bulk360_secret.strip():
        return True
    with session_scope() as db:
        return db.scalar(select(Bulk360Account.id).where(Bulk360Account.enabled.is_(True)).limit(1)) is not None


def dn_token() -> str:
    """The secret in the delivery-report address: SMS_BULK360_DN_TOKEN, else the console's."""
    env = get_settings().bulk360_dn_token
    if env:
        return env
    with session_scope() as db:
        row = db.get(Setting, "bulk360_dn_token")
        return (row.value or "") if row else ""


def wake() -> None:
    """Send what is waiting now rather than at the next round (an OTP should not wait)."""
    _wake.set()


def send(to_phone: str, text: str, acct: Account) -> Result:
    """One SMS through Bulk360 on [acct]. The number goes without "+" (international format)."""
    s = get_settings()
    st = _stat(acct.id)
    data = {"user": acct.key, "pass": acct.secret, "to": to_phone.lstrip("+"), "text": text, "detail": "1"}
    try:
        r = httpx.post(s.bulk360_url, data=data, timeout=20)
    except httpx.HTTPError as exc:
        return Result(False, error=f"Bulk360 could not be reached ({type(exc).__name__})")
    try:
        j = r.json()
    except ValueError:
        return Result(False, error=f"Bulk360 answered HTTP {r.status_code} without JSON")
    if not isinstance(j, dict):
        return Result(False, error="Bulk360 gave an answer get.sms does not understand")
    raw = str(j.get("code", "")).strip()
    code = int(raw) if raw.isdigit() else None
    if code == 200:
        if j.get("balance") is not None:
            st.update(balance=str(j.get("balance")), currency=j.get("currency"), at=iso(utcnow()))
        st.update(error=None, error_at=None, sent=st["sent"] + 1, used_at=iso(utcnow()))
        return Result(True, ref=str(j.get("ref") or "").strip()[:80] or None)
    desc = str(j.get("desc") or "").strip()[:200]
    error = f"Bulk360 {raw or r.status_code}: {desc or 'refused'}"
    if code in CODE_HELP:
        error += f" ({CODE_HELP[code]})"
        st.update(error=error, error_at=iso(utcnow()))
        log.warning("%s (account %s)", error, acct.name)
    return Result(False, error=error[:500], permanent=code in PERMANENT, account_error=code in ACCOUNT_ERRORS)


def _phone_ready(devices: list[Device], client: ApiClient | None, now) -> bool:  # noqa: ANN001
    ids = (client.device_ids if client else None) or []
    return any(d.enabled and service.is_online(d, now) and (not ids or d.id in ids) for d in devices)


def _pick(db: Session) -> list[str]:
    """Marks the SMS due for Bulk360 as being sent by it, and returns their ids."""
    s = get_settings()
    now = utcnow()
    late = now - timedelta(seconds=s.fallback_after_seconds)
    retry_after = now - timedelta(seconds=RETRY_SECONDS)
    rows = db.scalars(select(Message)
                      .where(Message.status == "queued", Message.expires_at > now,
                             or_(Message.route == "bulk360", Message.route == "fallback"))
                      .order_by(Message.priority, Message.created_at).limit(500)).all()
    devices: list[Device] | None = None
    picked: list[str] = []
    for m in rows:
        if m.route == "fallback":
            if m.pin_device_id:
                continue
            if m.created_at > late:
                devices = devices if devices is not None else list(db.scalars(select(Device)))
                if _phone_ready(devices, m.client, now):
                    continue  # a phone should take it soon
        elif m.claimed_at is not None and m.claimed_at > retry_after:
            continue  # its last try failed just now
        m.route, m.status, m.provider, m.device_id, m.claimed_at = "bulk360", "sending", "bulk360", None, now
        m.attempts += 1
        picked.append(m.id)
        if len(picked) >= ROUND_LIMIT:
            break
    return picked


def _stuck(db: Session) -> None:
    """Handed to Bulk360 but get.sms stopped before its answer: not sent again, in case it went."""
    since = utcnow() - timedelta(minutes=STUCK_MINUTES)
    for m in db.scalars(select(Message).where(Message.status == "sending", Message.provider == "bulk360",
                                              Message.provider_ref.is_(None), Message.claimed_at < since)):
        m.status, m.finished_at = "failed", utcnow()
        m.error = "get.sms stopped while handing it to Bulk360; not sent again in case it went out"
        webhooks.message_event(m)
        service._otp_failed(db, m)  # noqa: SLF001


def _send_with_failover(to: str, text: str, accts: list[Account]) -> tuple[Result, Account | None]:
    """Tries the accounts in order; an account error moves on to the next one."""
    res = Result(False, error="no Bulk360 account is switched on for it", permanent=True)
    for a in accts:
        res = send(to, text, a)
        if res.ok or not res.account_error:
            return res, a
        log.info("Bulk360 account %s cannot send (%s); trying the next one", a.name, res.error)
    return res, None


def dispatch_once() -> int:
    """One round: send every SMS due for Bulk360. Returns how many were handed over."""
    if not enabled():
        return 0
    with _send_lock:
        with service._claim_lock, session_scope() as db:  # noqa: SLF001 - phones claim under the same lock
            _stuck(db)
            ids = _pick(db)
            all_accts = accounts(db)
        done = 0
        for mid in ids:
            with session_scope() as db:
                m = db.get(Message, mid)
                to, text = (m.to_phone, m.body) if m else (None, None)
                pinned = m.client.bulk360_account_id if m is not None and m.client is not None else None
            if m is None:
                continue
            accts = [a for a in all_accts if a.id == pinned] if pinned else all_accts
            if not text:
                res, used = Result(False, error="the text was erased", permanent=True), None
            elif not accts:
                res, used = Result(False, error="this app's Bulk360 account is switched off or removed",
                                   permanent=True), None
            else:
                res, used = _send_with_failover(to, text, accts)
            with session_scope() as db:
                m = db.get(Message, mid)
                if m is None or m.status != "sending" or m.provider != "bulk360":
                    continue
                now = utcnow()
                if used is not None:
                    m.bulk360_account = used.id
                if res.ok:
                    m.status, m.provider_ref, m.sent_at, m.finished_at, m.error = "sent", res.ref, now, now, None
                    webhooks.message_event(m)
                    done += 1
                elif res.permanent or m.expires_at <= now:
                    m.status, m.finished_at, m.error = "failed", now, res.error
                    webhooks.message_event(m)
                    service._otp_failed(db, m)  # noqa: SLF001
                else:
                    m.status, m.error = "queued", res.error  # tried again after RETRY_SECONDS
        return done


def loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            dispatch_once()
        except Exception:  # noqa: BLE001
            log.exception("Bulk360 round failed")
        _wake.wait(3)
        _wake.clear()


# --- delivery reports -------------------------------------------------------------------------
_FINAL_DELIVERY = ("delivered", "undelivered")


def _digits(v: str | None) -> str:
    return "".join(ch for ch in (v or "") if ch.isdigit())


def _by_ref(db: Session, ref: str) -> Message | None:
    return db.scalar(select(Message).where(Message.provider_ref == ref, Message.provider == "bulk360")
                     .order_by(Message.created_at.desc()).limit(1))


def delivery_report(db: Session, msgid: str | None, status: str | None, error_code: str | None,
                    msisdn: str | None, operator: str | None) -> Message | None:
    """A delivery report Bulk360 forwarded. msgid is the send's ref, or ref-N for the Nth number."""
    ref = (msgid or "").strip()[:80]
    if not ref:
        return None
    m = _by_ref(db, ref)
    if m is None and (match := re.fullmatch(r"(.+)-(\d+)", ref)):
        m = _by_ref(db, match.group(1))
    if m is None:
        return None
    if msisdn and _digits(msisdn) != _digits(m.to_phone):
        log.warning("delivery report for %s names another number; ignored", m.id)
        return None
    st = (status or "").strip().lower()[:20]
    if not st:
        return m
    if m.delivery == "delivered" and st != "delivered":
        return m  # Bulk360: the last report counts, but a SENT after DELIVERED is still delivered
    changed = st != m.delivery
    m.delivery = st
    m.delivery_error = (error_code or "").strip()[:20] or None
    m.operator = (operator or "").strip().lower()[:20] or m.operator
    if st == "delivered" and m.delivered_at is None:
        m.delivered_at = utcnow()
    if changed and st in _FINAL_DELIVERY:
        webhooks.delivery_event(m)
    return m


def account_view(a: Account) -> dict:
    """An account as the console shows it: never the secret, only the start of the key."""
    st = _stat(a.id)
    return {"id": a.id, "name": a.name, "key_prefix": a.key[:6] + "…" if len(a.key) > 6 else "…",
            "enabled": a.enabled, "source": a.source, "balance": st["balance"], "currency": st["currency"],
            "balance_at": st["at"], "last_error": st["error"], "last_error_at": st["error_at"],
            "sent": st["sent"], "used_at": st["used_at"]}


def status() -> dict:
    s = get_settings()
    with session_scope() as db:
        accts = accounts(db, enabled_only=False)
    views = [account_view(a) for a in accts]
    on = [v for v in views if v["enabled"]]
    latest_err = max((v for v in on if v["last_error"]), key=lambda v: v["last_error_at"] or "", default=None)
    latest_bal = max((v for v in on if v["balance"] is not None), key=lambda v: v["balance_at"] or "", default=None)
    return {"enabled": bool(on), "delivery_reports": bool(dn_token()), "dn_token_from_env": bool(s.bulk360_dn_token),
            "incoming": bool(mo_token()), "mo_token_from_env": bool(s.bulk360_mo_token), "mo_number": mo_number(),
            "fallback_after_seconds": s.fallback_after_seconds, "accounts": views,
            "last_balance": latest_bal["balance"] if latest_bal else None,
            "last_currency": latest_bal["currency"] if latest_bal else None,
            "last_at": latest_bal["balance_at"] if latest_bal else None,
            "last_error": latest_err["last_error"] if latest_err else None,
            "last_error_at": latest_err["last_error_at"] if latest_err else None}


def read_balance(status_code: int, raw: str) -> tuple[dict | None, str | None]:
    """({balance, currency, credits}, None) or (None, error) from Bulk360's balance answer.

    Documented: {"status": "success", "description": {"currency": "MYR", "balance": "935.0378",
    "country": "MYS", "credits": 11402}}; errors {"status": 401, "description": "Invalid ..."}.
    Bulk360's own example is not valid JSON (an unquoted success, trailing commas), so a
    balance is also read from the text when the JSON does not parse."""
    import json
    try:
        j = json.loads(raw)
    except ValueError:
        j = None
    if isinstance(j, dict):
        d = j.get("description") if isinstance(j.get("description"), dict) else j
        if d.get("balance") is not None:
            return {"balance": str(d["balance"]), "currency": d.get("currency"), "credits": d.get("credits")}, None
        status = j.get("status", j.get("code", status_code))
        desc = j.get("description") if isinstance(j.get("description"), str) else j.get("desc")
        code = int(status) if str(status).isdigit() else None
        help_ = f" ({CODE_HELP[code]})" if code in CODE_HELP else ""
        return None, f"Bulk360 {status}: {desc or 'no balance in the answer'}{help_}"
    m = re.search(r'"balance"\s*:\s*"?([0-9]+(?:\.[0-9]+)?)', raw)
    if m:
        cur = re.search(r'"currency"\s*:\s*"([A-Za-z]{3})"', raw)
        return {"balance": m.group(1), "currency": cur.group(1) if cur else None, "credits": None}, None
    return None, f"Bulk360 answered HTTP {status_code} with no balance"


def balance(acct: Account) -> dict:
    """The account's balance, asked of Bulk360 now (or the last one a send returned)."""
    s = get_settings()
    st = _stat(acct.id)
    try:
        r = httpx.get(s.bulk360_balance_url, params={"user": acct.key, "pass": acct.secret, "country": "MYS"},
                      timeout=15)
        got, err = read_balance(r.status_code, r.text)
    except httpx.HTTPError as exc:
        got, err = None, f"Bulk360 could not be asked ({type(exc).__name__})"
    if got is not None:
        st.update(balance=got["balance"], currency=got["currency"], at=iso(utcnow()), error=None, error_at=None)
        return account_view(acct) | {"source_of_balance": "now", "credits": got["credits"]}
    st.update(error=err, error_at=iso(utcnow()))
    return account_view(acct) | {"source_of_balance": "last_send", "error": err}


# --- incoming SMS (Bulk360 2-way) ------------------------------------------------------------------
# Bulk360's public API guide does not describe the Incoming Message Hook, so the usual names are
# all accepted. A request with none of them is recorded (field names only) so the format shows.
_FROM_KEYS = ("from", "msisdn", "sender", "originator", "mobile", "source", "phone", "src", "mo_from")
_TEXT_KEYS = ("text", "message", "msg", "body", "content", "sms", "mo_text", "keyword_text")
_TO_KEYS = ("to", "shortcode", "short_code", "dest", "destination", "receiver", "recipient", "dst", "longcode")
_ID_KEYS = ("msgid", "msg_id", "moid", "mo_id", "id", "message_id", "messageid", "ref", "refid")
_TIME_KEYS = ("timestamp", "time", "datetime", "date", "received_at", "receivedtime", "rcvd")
_CODING_KEYS = ("coding", "charset", "encoding", "dcs", "type")


def _first(p: dict, keys: tuple[str, ...]) -> str | None:
    low = {k.lower().replace("-", "_"): v for k, v in p.items()}
    for k in keys:
        v = low.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return None


def _decode_text(text: str, coding: str | None) -> str:
    """Unicode SMS often arrive as hex UCS-2 (e.g. 0048006900 = "Hi"); plain text stays as it is."""
    c = (coding or "").strip().lower()
    hexlike = len(text) >= 4 and len(text) % 4 == 0 and re.fullmatch(r"[0-9A-Fa-f]+", text) is not None
    if hexlike and (c in ("8", "ucs2", "ucs-2", "unicode", "utf-16", "utf16", "utf-16be", "2") or not c):
        try:
            decoded = bytes.fromhex(text).decode("utf-16-be")
            if decoded.isprintable() or c:
                return decoded
        except (ValueError, UnicodeDecodeError):
            pass
    return text


def _parse_time(v: str | None):  # noqa: ANN202
    from datetime import UTC, datetime
    if not v:
        return None
    v = v.strip()
    if v.isdigit() and len(v) in (10, 13):
        return datetime.fromtimestamp(int(v[:10]), UTC).replace(tzinfo=None)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y%m%d%H%M%S"):
        try:  # Bulk360 is in Malaysia: a time without a zone is Malaysian time (UTC+8)
            return datetime.strptime(v[:19], fmt) - timedelta(hours=8)
        except ValueError:
            continue
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return d.astimezone(UTC).replace(tzinfo=None) if d.tzinfo else d - timedelta(hours=8)
    except ValueError:
        return None


def _international(number: str) -> str:
    """60123456789 -> +60123456789 (Bulk360 leaves out the +); short codes and names stay as they are."""
    n = number.strip()
    if n.startswith("+") or not n.replace(" ", "").isdigit():
        return n
    digits = re.sub(r"\D", "", n)
    return "+" + digits if len(digits) >= 7 else n


def parse_incoming(params: dict) -> dict | None:
    """{from, text, to, ref, received_at} from Bulk360's call, or None when it has no sender or text."""
    sender, text = _first(params, _FROM_KEYS), _first(params, _TEXT_KEYS)
    if not sender or text is None:
        return None
    to = _first(params, _TO_KEYS)
    return {"from": _international(sender), "text": _decode_text(text, _first(params, _CODING_KEYS)),
            "to": _international(to) if to else to, "ref": _first(params, _ID_KEYS),
            "received_at": _parse_time(_first(params, _TIME_KEYS))}


def incoming(db: Session, params: dict) -> str:
    """One incoming SMS from Bulk360: stored, then OTP by SMS or the apps that take received SMS."""
    from .db import audit
    p = parse_incoming(params)
    if p is None:
        audit(db, "system", "bulk360.incoming_unrecognised", detail="fields: " + ", ".join(sorted(params))[:400])
        log.warning("Bulk360 incoming message without a sender or text; fields: %s", ", ".join(sorted(params)))
        return "unrecognised"
    to = p["to"] or mo_number() or None
    i = service.receive_external(db, "bulk360", p["from"], p["text"], p["received_at"], to, p["ref"])
    return "duplicate" if i is None else "received"


def mo_token() -> str:
    env = get_settings().bulk360_mo_token
    if env:
        return env
    with session_scope() as db:
        row = db.get(Setting, "bulk360_mo_token")
        return (row.value or "") if row else ""


def mo_number() -> str:
    """Bulk360's 2-way number users text, as set in the Bulk360 tab."""
    with session_scope() as db:
        row = db.get(Setting, "bulk360_mo_number")
        return (row.value or "") if row else ""
