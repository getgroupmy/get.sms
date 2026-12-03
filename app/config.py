"""Runtime configuration. Every setting can be overridden with an SMS_* env var."""
from __future__ import annotations

import base64
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SMS_", env_file=".env", extra="ignore")

    # --- required secrets -------------------------------------------------
    admin_token: str  # protects /admin/*; at least 24 chars
    storage_key: str  # base64 of 32 random bytes; encrypts message text at rest

    # --- paths ------------------------------------------------------------
    data_dir: Path = Path("/data")
    database_url: str = ""  # default: sqlite file inside data_dir

    # --- numbers ------------------------------------------------------------
    # A number typed without "+" and starting with 0 gets this country code
    # (012-345 6789 -> +60123456789). Empty: such numbers are refused.
    default_country_code: str = "60"
    timezone: str = "Asia/Kuala_Lumpur"  # hourly reports: hours, days and months in this zone

    # --- queue --------------------------------------------------------------
    max_attempts: int = 3  # a message that failed this many times is "failed"
    stale_sending_minutes: int = 5  # a claimed message with no report goes back to the queue
    default_ttl_minutes: int = 60  # a queued message no phone took by then is "expired"
    claim_limit: int = 10  # messages a phone takes per ask
    # The longest a quiet phone waits between asks (5-60 s). Nothing pushes to
    # the phone, so this is also the longest an OTP waits for a quiet gateway.
    poll_max_seconds: int = 15
    offline_after_seconds: int = 180  # no heartbeat for this long = offline
    pair_code_minutes: int = 10

    # --- OTP ------------------------------------------------------------------
    otp_ttl_seconds: int = 300
    otp_max_attempts: int = 5
    otp_resend_seconds: int = 30  # per number and app
    # OTP by SMS request (users text the app's number), for the whole server. Each app also
    # switches its two variants on or off (console → Apps, or PATCH /v1/sms-otp).
    otp_by_sms: bool = True

    # --- housekeeping -------------------------------------------------------
    retention_days: int = 30  # message and inbox text is erased after this (0 = keep)
    webhook_timeout_seconds: float = 10.0
    public_url: str = "https://sms.getcdn.link"
    # Where "Fetch from GitHub" gets the Gateway APK (Phones → Gateway app); empty: upload only.
    apk_source_url: str = "https://github.com/getgroupmy/get.sms/releases/download/gateway-latest/getsms-gateway.apk"
    # Changelog → Build new APK: GitHub Actions builds the Gateway app; get.sms downloads the result.
    # A fine-grained token for this repository with Actions: read and write. Empty: no builds.
    github_token: str = ""
    # In-app updates: phones install a newer Gateway app from /app by themselves when quiet.
    # False: they only offer it (a button in the app), or update when asked from the console.
    app_auto_update: bool = True
    github_repo: str = "getgroupmy/get.sms"
    apk_workflow: str = "gateway.yml"
    cors_origins: str = ""  # comma separated; empty = no CORS

    # --- Bulk360 (sms.360.my): a paid route besides the phones ---------------------------------
    # From Bulk360's Configurations > HTTP API > Create Connection. Empty: no Bulk360 route.
    bulk360_key: str = ""  # APP_KEY
    bulk360_secret: str = ""  # APP_SECRET
    # The secret last part of the delivery-report address Bulk360 calls:
    # {public_url}/bulk360/dn/{bulk360_dn_token}. Empty: delivery reports are refused.
    bulk360_dn_token: str = ""
    # Incoming SMS (Bulk360 2-way): Bulk360 calls {public_url}/bulk360/mo/{this}. Empty: the one
    # made in the console's Bulk360 tab (or none).
    bulk360_mo_token: str = ""
    bulk360_url: str = "https://sms.360.my/gw/bulk360/v3_0/send.php"
    bulk360_balance_url: str = "https://sms.360.my/api/balance/v3_0/getBalance"
    # Route "fallback": a queued SMS no phone has taken after this many seconds goes by Bulk360
    # (at once when none of the app's phones is online, or after the phones used up their tries).
    fallback_after_seconds: int = 60

    @property
    def bulk360_enabled(self) -> bool:
        return bool(self.bulk360_key.strip() and self.bulk360_secret.strip())

    @field_validator("bulk360_dn_token", "bulk360_mo_token")
    @classmethod
    def _dn_token_strong(cls, v: str) -> str:
        if v and len(v) < 24:
            raise ValueError("SMS_BULK360_DN_TOKEN and SMS_BULK360_MO_TOKEN must be at least 24 characters (or empty)")
        return v

    @field_validator("admin_token")
    @classmethod
    def _admin_token_strong(cls, v: str) -> str:
        if len(v) < 24:
            raise ValueError("SMS_ADMIN_TOKEN must be at least 24 characters")
        return v

    @field_validator("storage_key")
    @classmethod
    def _storage_key_valid(cls, v: str) -> str:
        try:
            raw = base64.b64decode(v, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("SMS_STORAGE_KEY must be base64") from exc
        if len(raw) != 32:
            raise ValueError("SMS_STORAGE_KEY must decode to exactly 32 bytes")
        return v

    @field_validator("poll_max_seconds")
    @classmethod
    def _poll_range(cls, v: int) -> int:
        if not 5 <= v <= 60:
            raise ValueError("SMS_POLL_MAX_SECONDS must be 5-60")
        return v

    @property
    def storage_key_bytes(self) -> bytes:
        return base64.b64decode(self.storage_key)

    @property
    def db_url(self) -> str:
        return self.database_url or f"sqlite:///{self.data_dir / 'sms.db'}"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
