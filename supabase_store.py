from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    JSON,
    and_,
    Boolean,
    case,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    create_engine,
    delete,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, joinedload, mapped_column, relationship, sessionmaker
from sqlalchemy.pool import NullPool

from config import read_bool_env as _read_bool_env, read_int_env as _read_int_env
from phone_utils import normalize_phone, phone_lookup_candidates

# JSONB on Postgres (binary, indexable, deduped keys); plain JSON elsewhere (e.g. SQLite tests).
_JSONB = JSON().with_variant(JSONB(), "postgresql")

APP_TIMEZONE = timezone(timedelta(hours=3), name="GMT+3")

LOGGER = logging.getLogger("uvicorn.error")

# eSIM Access quotes package prices in 1/10000 of the provider currency unit
# (e.g. price 23000 == 2.30 USD). Normalize to provider-currency major units
# before applying the FX rate so the IQD sale price is correct.
ESIM_ACCESS_PRICE_UNIT = 10000

# Consumer IQD prices are rounded to the nearest 250 dinars (half-up).
IQD_ROUNDING_STEP = 250

PROVIDER_WAITING_STATUS = "PROVIDER_WAITING"


def round_to_step(value: int, step: int = IQD_ROUNDING_STEP) -> int:
    if step <= 0:
        return int(value)
    return int((value + step / 2) // step) * step


def parse_provider_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


# Canonical eSIM app_status values used internally.
# Provider responses sometimes use non-canonical variants (CANCEL vs CANCELLED,
# GOT_RESOURCE for "ordered but not installed yet", USED_UP for data-exhausted).
# normalize_esim_status() funnels all of them down to one of these so backend
# logic that switches on app_status doesn't miss edge cases.
_ESIM_STATUS_ALIASES: dict[str, str] = {
    # provider raw → canonical
    "GOT_RESOURCE": "INACTIVE",   # purchased, profile reserved, not yet installed
    "RELEASED": "INACTIVE",       # alias some providers use
    "NEW": "INACTIVE",
    "INSTALLED": "INACTIVE",      # downloaded to the device but not activated
    "INSTALLATION": "INACTIVE",   # eSIM Access transitional status during install
    "DISABLED": "SUSPENDED",      # provider variant — user/carrier paused the line
    "DELETED": "CANCELLED",       # provider variant for hard-deleted profile
    # Provider-active states (first carrier handshake / data session live)
    # are only treated as app-active after install is confirmed; the
    # resolver guards this. eSIM Access uses three spellings interchangeably
    # for the post-install "carrier sees the device" state — keep them all
    # mapped to ACTIVE so a provider that returns the noun form "Onboard"
    # behaves identically to the gerund "Onboarding".
    "ONBOARD": "ACTIVE",
    "ONBOARDED": "ACTIVE",
    "ONBOARDING": "ACTIVE",
    "IN_USE": "ACTIVE",
    "ENABLED": "ACTIVE",
    "ACTIVE": "ACTIVE",
    "PROVIDER_WAITING": PROVIDER_WAITING_STATUS,
    "CANCEL": "CANCELLED",
    "CANCELED": "CANCELLED",      # US spelling -> our canonical UK spelling
    "CANCELLED": "CANCELLED",
    "USED_UP": "EXPIRED",         # data exhausted; surface as expired in UI
    "USED_EXPIRED": "EXPIRED",    # provider variant for data-exhausted + past-expiry
    "ENDOFLIFE": "EXPIRED",
    "EXPIRED": "EXPIRED",
    "REVOKED": "REVOKED",
    "SUSPENDED": "SUSPENDED",
    "REFUNDED": "REFUNDED",
    "BOOKED": "BOOKED",
}


def normalize_esim_status(raw: str | None) -> str | None:
    """Map any provider-supplied status to our canonical app_status vocabulary.

    Returns None when input is None or unmappable (so callers can decide
    whether to keep their default). Unknown statuses are upper-cased and
    returned as-is (defensive — we don't silently lose data).
    """
    if raw is None:
        return None
    key = str(raw).strip().upper()
    if not key:
        return None
    return _ESIM_STATUS_ALIASES.get(key, key)


_TERMINAL_ESIM_STATUSES = {"CANCELLED", "EXPIRED", "REVOKED", "REFUNDED"}
_PROVIDER_INSTALL_SIGNAL_STATUSES = {
    "INSTALLATION",
    "INSTALLED",
    "ONBOARD",
    "ONBOARDED",
    "ENABLED",
    "ONBOARDING",
    "IN_USE",
    "ACTIVE",
}


def _is_terminal_esim_status(status: str | None) -> bool:
    return (normalize_esim_status(status) or "").upper() in _TERMINAL_ESIM_STATUSES


def _has_provider_active_signal(*statuses: str | None) -> bool:
    return any((normalize_esim_status(status) or "").upper() == "ACTIVE" for status in statuses)


def _has_provider_install_signal(*statuses: str | None) -> bool:
    return any(str(status or "").strip().upper() in _PROVIDER_INSTALL_SIGNAL_STATUSES for status in statuses)


def utcnow() -> datetime:
    return datetime.now(APP_TIMEZONE)


def parse_provider_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    iso_candidate = cleaned.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(iso_candidate)
    except ValueError:
        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M:%S%z",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M:%S%z",
        ):
            try:
                parsed = datetime.strptime(cleaned, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(APP_TIMEZONE)


def parse_provider_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            return int(cleaned)
        except ValueError:
            try:
                return int(float(cleaned))
            except ValueError:
                return None
    return None


def _pick_first_provider_int(payload: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        parsed = parse_provider_int(payload.get(key))
        if parsed is not None:
            return parsed
    return None


# eSIM Access reports these fields in bytes; suffix-tagged fields name their unit.
_BYTES_PROVIDER_KEYS = {"totalVolume", "orderUsage", "totalData", "dataUsage"}


def _provider_unit_for_key(key: str) -> str | None:
    lowered = key.lower()
    if lowered.endswith("bytes"):
        return "bytes"
    if lowered.endswith("kb"):
        return "kb"
    if lowered.endswith("mb"):
        return "mb"
    if key in _BYTES_PROVIDER_KEYS:
        return "bytes"
    return None


def _pick_first_provider_int_with_unit(
    payload: dict[str, Any], keys: tuple[str, ...]
) -> tuple[int | None, str | None]:
    for key in keys:
        parsed = parse_provider_int(payload.get(key))
        if parsed is not None:
            return parsed, _provider_unit_for_key(key)
    return None, None


def _usage_unit_from_hint(unit_hint: str | None, *, total_raw: int | None, used_raw: int | None) -> str:
    normalized = str(unit_hint or "").strip().lower()
    if "byte" in normalized:
        return "bytes"
    if "kb" in normalized or "kib" in normalized:
        return "kb"
    if "gb" in normalized or "gib" in normalized:
        return "gb"
    if "mb" in normalized or "mib" in normalized:
        return "mb"
    if normalized:
        # The provider sent an explicit unit we don't recognize. We still fall
        # back to the size heuristic below (so usage isn't lost), but surface it
        # so a provider unit-format change is visible instead of silently guessed.
        LOGGER.warning(
            "esim.usage_unit_unrecognized unit_hint=%r total_raw=%s used_raw=%s",
            unit_hint,
            total_raw,
            used_raw,
        )

    candidates = [value for value in (total_raw, used_raw) if value is not None]
    if not candidates:
        return "mb"
    max_value = max(candidates)
    # Heuristic fallback for legacy provider payloads missing explicit unit:
    # very large values are usually bytes, medium-large values usually KB.
    if max_value >= 5_000_000:
        return "bytes"
    if max_value >= 5_000:
        return "kb"
    return "mb"


def _usage_value_to_mb(value: int | None, unit: str) -> int | None:
    if value is None:
        return None
    if value < 0:
        return 0
    if unit == "bytes":
        return max(int(round(value / (1024 * 1024))), 0)
    if unit == "kb":
        return max(int(round(value / 1024)), 0)
    if unit == "gb":
        return max(int(round(value * 1024)), 0)
    return value


def normalize_usage_pair_to_mb(
    *,
    total_raw: int | None,
    used_raw: int | None,
    unit_hint: str | None = None,
) -> tuple[int | None, int | None, str]:
    detected_unit = _usage_unit_from_hint(unit_hint, total_raw=total_raw, used_raw=used_raw)
    total_mb = _usage_value_to_mb(total_raw, detected_unit)
    used_mb = _usage_value_to_mb(used_raw, detected_unit)
    return total_mb, used_mb, detected_unit


def normalize_database_url(database_url: str) -> str:
    normalized_url = database_url
    if database_url.startswith("postgresql://"):
        normalized_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)
    elif database_url.startswith("postgres://"):
        normalized_url = database_url.replace("postgres://", "postgresql+psycopg://", 1)

    if not _read_bool_env("SUPABASE_FORCE_TRANSACTION_POOLER", default=True):
        return normalized_url

    parsed = urlparse(normalized_url)
    hostname = (parsed.hostname or "").lower()
    if "pooler.supabase.com" not in hostname:
        return normalized_url
    if parsed.port not in (None, 5432):
        return normalized_url
    if parsed.port == 5432 and parsed.netloc.endswith(":5432"):
        return parsed._replace(netloc=parsed.netloc[:-5] + ":6543").geturl()
    # Some Supabase URLs omit the explicit port (psycopg defaults to 5432).
    # Add :6543 explicitly so runtime reliably uses transaction mode.
    return parsed._replace(netloc=f"{parsed.netloc}:6543").geturl()


def _build_postgres_options(*, is_supabase_database: bool, for_migrations: bool = False) -> str:
    options = ["-c timezone=Asia/Baghdad"]
    if for_migrations:
        statement_timeout = _read_int_env(
            "DATABASE_MIGRATION_STATEMENT_TIMEOUT_MS",
            15000 if is_supabase_database else 60000,
            minimum=0,
        )
    else:
        statement_timeout = _read_int_env(
            "DATABASE_STATEMENT_TIMEOUT_MS",
            5000 if is_supabase_database else 30000,
            minimum=0,
        )
    lock_timeout = _read_int_env(
        "DATABASE_LOCK_TIMEOUT_MS",
        3000 if is_supabase_database else 10000,
        minimum=0,
    )
    idle_transaction_timeout = _read_int_env(
        "DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS",
        10000 if is_supabase_database else 30000,
        minimum=0,
    )
    if statement_timeout > 0:
        options.append(f"-c statement_timeout={statement_timeout}")
    if lock_timeout > 0:
        options.append(f"-c lock_timeout={lock_timeout}")
    if idle_transaction_timeout > 0:
        options.append(f"-c idle_in_transaction_session_timeout={idle_transaction_timeout}")
    return " ".join(options)


def _read_pool_class_env(default: str = "auto") -> str:
    raw_value = os.getenv("DATABASE_POOL_CLASS")
    if raw_value is None:
        return default
    normalized = raw_value.strip().lower()
    if normalized in {"auto", "queue", "null"}:
        return normalized
    return default


def _is_supabase_pooler_url(database_url: str) -> bool:
    parsed = urlparse(database_url)
    hostname = (parsed.hostname or "").lower()
    return "pooler.supabase.com" in hostname


def _is_supabase_transaction_pooler_url(database_url: str) -> bool:
    if not _is_supabase_pooler_url(database_url):
        return False
    parsed = urlparse(database_url)
    return parsed.port == 6543


def _is_supabase_session_pooler_url(database_url: str) -> bool:
    if not _is_supabase_pooler_url(database_url):
        return False
    parsed = urlparse(database_url)
    return parsed.port in (None, 5432)


def build_database_connect_args(database_url: str, *, for_migrations: bool = False) -> dict[str, Any]:
    normalized_url = normalize_database_url(database_url)
    is_supabase_pooler = _is_supabase_pooler_url(normalized_url)
    default_connect_timeout = 3 if is_supabase_pooler else 10
    connect_args: dict[str, Any] = {
        "options": _build_postgres_options(
            is_supabase_database=is_supabase_pooler,
            for_migrations=for_migrations,
        ),
        "connect_timeout": _read_int_env(
            "DATABASE_CONNECT_TIMEOUT_SECONDS",
            default_connect_timeout,
            minimum=1,
        ),
        "application_name": os.getenv("DATABASE_APPLICATION_NAME", "tulip_mobile_backend"),
    }
    # TCP keepalives + tcp_user_timeout are the primary defense against indefinite
    # hangs. `connect_timeout` only bounds connection establishment and the server-side
    # statement_timeout only fires while a live backend is processing the session. When
    # the Supabase pooler (PgBouncer) or an intermediate NAT silently drops an idle
    # connection, the client socket has no way to notice and a checkout / pool_pre_ping
    # `SELECT 1` blocks forever -- which freezes the (single) async worker. Keepalives
    # make the kernel probe the peer so a dead socket errors out (then pool_pre_ping
    # evicts it and reconnects); tcp_user_timeout (libpq, ms, Linux-only) bounds how long
    # an unacked send waits before failing. All values are env-tunable. These are libpq
    # connection parameters that psycopg forwards to the driver and are harmless on any
    # Postgres connection.
    connect_args.update(
        {
            "keepalives": 1,
            "keepalives_idle": _read_int_env("DATABASE_TCP_KEEPALIVES_IDLE", 30, minimum=1),
            "keepalives_interval": _read_int_env("DATABASE_TCP_KEEPALIVES_INTERVAL", 10, minimum=1),
            "keepalives_count": _read_int_env("DATABASE_TCP_KEEPALIVES_COUNT", 3, minimum=1),
        }
    )
    tcp_user_timeout_ms = _read_int_env("DATABASE_TCP_USER_TIMEOUT_MS", 30000, minimum=0)
    if tcp_user_timeout_ms > 0:
        connect_args["tcp_user_timeout"] = tcp_user_timeout_ms
    if is_supabase_pooler:
        # Supabase pooler (PgBouncer) can fail with DuplicatePreparedStatement when
        # server-side prepared statements are enabled across pooled connections.
        connect_args["prepare_threshold"] = None
    return connect_args


# Orders Wings places on the shared eSIM Access account (transactionId prefix); Tulip skips them.
WINGS_TRANSACTION_PREFIX = "WINGS-"


class Base(DeclarativeBase):
    pass


class TimeMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class AppUser(TimeMixin, Base):
    __tablename__ = "app_users"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=lambda: str(uuid.uuid4()))
    phone: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(255))
    password_hash: Mapped[str | None] = mapped_column(String(255))
    # Bumping this invalidates every token minted for this account (see auth.py
    # require_active_subject). Sessions are otherwise unrevocable bearer tokens.
    token_epoch: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False, index=True)
    is_loyalty: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    preferred_language: Mapped[str | None] = mapped_column(String(8))
    preferred_currency: Mapped[str | None] = mapped_column(String(8))
    notifications_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    blocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Last app build this user was seen on (X-App-Version header, stamped by
    # GET /auth/me on every launch). Lets the admin panel show who is on the
    # latest published version. Migration 0047.
    app_version: Mapped[str | None] = mapped_column(String(32))
    app_version_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    customer_orders: Mapped[list["CustomerOrder"]] = relationship(back_populates="user")
    profiles: Mapped[list["ESimProfile"]] = relationship(back_populates="user")
    push_devices: Mapped[list["PushDevice"]] = relationship(back_populates="user", foreign_keys="PushDevice.user_id")


class AdminUser(TimeMixin, Base):
    __tablename__ = "admin_users"
    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=lambda: str(uuid.uuid4()))
    phone: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(255))
    password_hash: Mapped[str | None] = mapped_column(String(255))
    # See AppUser.token_epoch — same revocation mechanism for staff accounts.
    token_epoch: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(64), default="admin", nullable=False, index=True)
    can_manage_users: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    can_manage_orders: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    can_manage_pricing: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    can_manage_content: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    can_send_push: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    blocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    custom_fields: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)
    payment_attempts: Mapped[list["PaymentAttempt"]] = relationship(back_populates="admin_user")
    push_notifications: Mapped[list["PushNotification"]] = relationship(back_populates="sent_by_admin")
    push_devices: Mapped[list["PushDevice"]] = relationship(
        back_populates="admin_user",
        foreign_keys="PushDevice.admin_user_id",
    )


# Case-insensitive partial unique email indexes (created in migration 0035).
# Declared at module level so the column attributes exist; keeps models in sync
# with the DB so autogenerate does not try to drop them.
Index(
    "uq_app_users_email_ci",
    func.lower(AppUser.email),
    unique=True,
    postgresql_where=text("email IS NOT NULL"),
    sqlite_where=text("email IS NOT NULL"),
)
Index(
    "uq_admin_users_email_ci",
    func.lower(AdminUser.email),
    unique=True,
    postgresql_where=text("email IS NOT NULL"),
    sqlite_where=text("email IS NOT NULL"),
)


class PushDevice(TimeMixin, Base):
    __tablename__ = "push_devices"
    __table_args__ = (
        CheckConstraint(
            "(user_id IS NOT NULL AND admin_user_id IS NULL) OR "
            "(user_id IS NULL AND admin_user_id IS NOT NULL) OR "
            "(user_id IS NULL AND admin_user_id IS NULL)",
            name="ck_push_devices_has_owner",
        ),
        Index("ix_push_devices_user_active", "user_id", "active"),
        Index("ix_push_devices_admin_active", "admin_user_id", "active"),
        Index("ix_push_devices_last_seen", "last_seen_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    admin_user_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("admin_users.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    token: Mapped[str] = mapped_column(String(512), unique=True)
    platform: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    device_id: Mapped[str | None] = mapped_column(String(255), index=True)
    app_version: Mapped[str | None] = mapped_column(String(64))
    locale: Mapped[str | None] = mapped_column(String(32))
    timezone_name: Mapped[str | None] = mapped_column(String(64))
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    custom_fields: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)
    user: Mapped[AppUser | None] = relationship(back_populates="push_devices", foreign_keys=[user_id])
    admin_user: Mapped[AdminUser | None] = relationship(back_populates="push_devices", foreign_keys=[admin_user_id])


class PushNotification(TimeMixin, Base):
    __tablename__ = "push_notifications"
    __table_args__ = (
        Index("ix_push_notifications_status_created", "status", "created_at"),
        Index("ix_push_notifications_sender_created", "sent_by_admin_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=lambda: str(uuid.uuid4()))
    recipient_scope: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    data_payload: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)
    target_user_ids: Mapped[list[str]] = mapped_column(_JSONB, default=list, nullable=False)
    channel_id: Mapped[str] = mapped_column(String(64), default="general", nullable=False)
    image_url: Mapped[str | None] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(String(64), default="firebase_fcm", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="queued", nullable=False, index=True)
    success_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failure_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    invalid_token_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    invalid_tokens: Mapped[list[str]] = mapped_column(_JSONB, default=list, nullable=False)
    provider_response: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text)
    sent_by_admin_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("admin_users.id", ondelete="SET NULL"),
        index=True,
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_by_admin: Mapped[AdminUser | None] = relationship(back_populates="push_notifications")


class AppReleaseInfo(TimeMixin, Base):
    """Single-row table holding the current mobile app release metadata.

    Used by GET /api/v1/app/version-info so the mobile app can detect available
    updates and (when below `min_supported_version`) force the user to update.
    Updated by admins via PUT /api/v1/admin/app/version-info.
    """

    __tablename__ = "app_release_info"

    id: Mapped[int] = mapped_column(primary_key=True)  # Always 1 (singleton).
    latest_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1.0.0")
    min_supported_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1.0.0")
    app_store_url: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    play_store_url: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    release_notes_en: Mapped[str | None] = mapped_column(Text)
    release_notes_ar: Mapped[str | None] = mapped_column(Text)
    release_notes_ku: Mapped[str | None] = mapped_column(Text)


# Display metadata for known currencies. The exchange_rates rows own the *rate*
# (IQD per 1 unit — universal currency conversion); per-currency presentation
# (symbol / decimals / position / flag / enabled) can be overridden per row via
# custom_fields, else these sensible defaults apply. Markup is NOT here — it is a
# service-scoped pricing concern (pricing_rules), not a currency concern.
CURRENCY_DISPLAY_DEFAULTS: dict[str, dict[str, Any]] = {
    "IQD": {"symbol": "IQD", "name": "Iraqi Dinar", "decimals": 0, "position": "suffix", "flag": "IQ"},
    "USD": {"symbol": "$", "name": "US Dollar", "decimals": 2, "position": "prefix", "flag": "US"},
    "EUR": {"symbol": "€", "name": "Euro", "decimals": 2, "position": "prefix", "flag": "EU"},
    "GBP": {"symbol": "£", "name": "British Pound", "decimals": 2, "position": "prefix", "flag": "GB"},
    "AED": {"symbol": "AED", "name": "UAE Dirham", "decimals": 2, "position": "suffix", "flag": "AE"},
    "TRY": {"symbol": "₺", "name": "Turkish Lira", "decimals": 2, "position": "prefix", "flag": "TR"},
}


def build_currency_meta(code: str, *, rate: float, custom_fields: dict[str, Any] | None = None) -> dict[str, Any]:
    """One currency entry for the public /currencies contract: pure `rate`
    (IQD per 1 unit) + presentation metadata (custom_fields override defaults)."""
    code = (code or "").upper()
    custom = custom_fields or {}
    base = CURRENCY_DISPLAY_DEFAULTS.get(
        code, {"symbol": code, "name": code, "decimals": 2, "position": "prefix", "flag": code[:2]}
    )
    try:
        decimals = max(int(custom.get("decimals", base["decimals"])), 0)
    except (TypeError, ValueError):
        decimals = base["decimals"]
    enabled = custom.get("enabled", custom.get("enable", True))
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in {"0", "false", "no", "off", ""}
    position = str(custom.get("position") or base["position"])
    if position not in {"prefix", "suffix"}:
        position = base["position"]
    return {
        "code": code,
        "rate": float(rate),
        "symbol": str(custom.get("symbol") or base["symbol"]),
        "name": str(custom.get("name") or base["name"]),
        "decimals": decimals,
        "position": position,
        "flag": str(custom.get("flag") or base["flag"]),
        "enabled": bool(enabled),
    }


_RULE_SCOPE_SPECIFICITY = {"package": 4, "country": 3, "provider": 2, "global": 1}


def _best_scoped_rule(rules: list, *, package_code: str | None, country_code: str | None, provider_code: str | None):
    """In-memory equivalent of get_best_pricing_rule's resolution (package >
    country > provider > global, then priority/created_at/id), used to quote a
    whole catalog without an N+1 DB query per package."""
    def matches(r) -> bool:
        scope = r.rule_scope
        if scope == "global":
            return True
        if scope == "package":
            return bool(package_code) and r.package_code == package_code
        if scope == "country":
            return bool(country_code) and r.country_code == country_code
        if scope == "provider":
            return bool(provider_code) and r.provider_code == provider_code
        return False

    candidates = [r for r in rules if matches(r)]
    if not candidates:
        return None
    candidates.sort(
        key=lambda r: (_RULE_SCOPE_SPECIFICITY.get(r.rule_scope, 0), r.priority, r.created_at, r.id),
        reverse=True,
    )
    return candidates[0]


class ExchangeRate(TimeMixin, Base):
    __tablename__ = "exchange_rates"
    __table_args__ = (
        Index(
            "ix_exchange_rates_lookup_active",
            "base_currency",
            "quote_currency",
            "active",
            "effective_at",
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    base_currency: Mapped[str] = mapped_column(String(8), index=True)
    quote_currency: Mapped[str] = mapped_column(String(8), index=True)
    rate: Mapped[float] = mapped_column(Float, nullable=False)
    source: Mapped[str | None] = mapped_column(String(120))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    custom_fields: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)


class PricingRule(TimeMixin, Base):
    __tablename__ = "pricing_rules"
    __table_args__ = (
        Index(
            "ix_pricing_rules_active_scope",
            "service_type",
            "active",
            "rule_scope",
            "package_code",
            "country_code",
            "provider_code",
            "priority",
            "created_at",
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    service_type: Mapped[str] = mapped_column(String(32), index=True, default="esim")
    rule_scope: Mapped[str] = mapped_column(String(32), index=True, default="global")
    country_code: Mapped[str | None] = mapped_column(String(8), index=True)
    package_code: Mapped[str | None] = mapped_column(String(120), index=True)
    provider_code: Mapped[str | None] = mapped_column(String(80), index=True)
    adjustment_type: Mapped[str] = mapped_column(String(16), default="percent", nullable=False)
    adjustment_value: Mapped[float] = mapped_column(Float, nullable=False)
    applies_to: Mapped[str] = mapped_column(String(32), default="provider_cost", nullable=False)
    currency_code: Mapped[str | None] = mapped_column(String(8))
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)
    custom_fields: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)


class DiscountRule(TimeMixin, Base):
    __tablename__ = "discount_rules"
    __table_args__ = (
        Index(
            "ix_discount_rules_active_scope",
            "service_type",
            "active",
            "rule_scope",
            "package_code",
            "country_code",
            "provider_code",
            "priority",
            "created_at",
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    service_type: Mapped[str] = mapped_column(String(32), index=True, default="esim")
    rule_scope: Mapped[str] = mapped_column(String(32), index=True, default="global")
    country_code: Mapped[str | None] = mapped_column(String(8), index=True)
    package_code: Mapped[str | None] = mapped_column(String(120), index=True)
    provider_code: Mapped[str | None] = mapped_column(String(80), index=True)
    discount_type: Mapped[str] = mapped_column(String(16), default="percent", nullable=False)
    discount_value: Mapped[float] = mapped_column(Float, nullable=False)
    applies_to: Mapped[str] = mapped_column(String(32), default="provider_cost", nullable=False)
    currency_code: Mapped[str | None] = mapped_column(String(8))
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(Text)
    custom_fields: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)


class FeaturedLocation(TimeMixin, Base):
    __tablename__ = "featured_locations"
    __table_args__ = (
        Index("ix_featured_locations_public_lookup", "service_type", "enabled", "is_popular", "sort_order", "updated_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(255))
    service_type: Mapped[str] = mapped_column(String(32), index=True, default="esim")
    location_type: Mapped[str] = mapped_column(String(32), default="country")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_popular: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    custom_fields: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)


class CustomerOrder(TimeMixin, Base):
    __tablename__ = "customer_orders"
    __table_args__ = (
        Index("ix_customer_orders_user_booked_created", "user_id", "booked_at", "created_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("app_users.id", ondelete="SET NULL"), index=True)
    order_number: Mapped[str] = mapped_column(String(64), unique=True)
    order_status: Mapped[str] = mapped_column(String(80), default="BOOKED", nullable=False, index=True)
    currency_code: Mapped[str | None] = mapped_column(String(8))
    exchange_rate: Mapped[float | None] = mapped_column(Float)
    subtotal_minor: Mapped[int | None] = mapped_column(Integer)
    markup_minor: Mapped[int | None] = mapped_column(Integer)
    discount_minor: Mapped[int | None] = mapped_column(Integer, default=0)
    total_minor: Mapped[int | None] = mapped_column(Integer)
    refunded_minor: Mapped[int | None] = mapped_column(Integer, default=0)
    payment_method: Mapped[str | None] = mapped_column(String(32), index=True)
    payment_provider: Mapped[str | None] = mapped_column(String(64), index=True)
    booked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    user: Mapped[AppUser | None] = relationship(back_populates="customer_orders")
    order_items: Mapped[list["OrderItem"]] = relationship(back_populates="customer_order")
    lifecycle_events: Mapped[list["ESimLifecycleEvent"]] = relationship(back_populates="customer_order")
    payment_attempts: Mapped[list["PaymentAttempt"]] = relationship(back_populates="customer_order")


class OrderItem(TimeMixin, Base):
    __tablename__ = "order_items"
    __table_args__ = (
        Index(
            "ix_order_items_customer_order_service_booked_created",
            "customer_order_id",
            "service_type",
            "booked_at",
            "created_at",
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    customer_order_id: Mapped[int] = mapped_column(ForeignKey("customer_orders.id", ondelete="CASCADE"), index=True)
    service_type: Mapped[str] = mapped_column(String(32), default="esim", nullable=False, index=True)
    item_status: Mapped[str] = mapped_column(String(80), default="BOOKED", nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(80), default="esim_access", nullable=False)
    provider_order_no: Mapped[str | None] = mapped_column(String(120), unique=True)
    provider_transaction_id: Mapped[str | None] = mapped_column(String(255), unique=True)
    provider_status: Mapped[str | None] = mapped_column(String(80))
    country_code: Mapped[str | None] = mapped_column(String(8), index=True)
    country_name: Mapped[str | None] = mapped_column(String(255))
    package_code: Mapped[str | None] = mapped_column(String(120), index=True)
    package_slug: Mapped[str | None] = mapped_column(String(120), index=True)
    package_name: Mapped[str | None] = mapped_column(String(255))
    quantity: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    provider_price_minor: Mapped[int | None] = mapped_column(Integer)
    markup_minor: Mapped[int | None] = mapped_column(Integer)
    discount_minor: Mapped[int | None] = mapped_column(Integer)
    sale_price_minor: Mapped[int | None] = mapped_column(Integer)
    refund_amount_minor: Mapped[int | None] = mapped_column(Integer)
    payment_method: Mapped[str | None] = mapped_column(String(32), index=True)
    payment_provider: Mapped[str | None] = mapped_column(String(64), index=True)
    applied_pricing_rule_id: Mapped[int | None] = mapped_column(Integer)
    applied_discount_rule_id: Mapped[int | None] = mapped_column(Integer)
    applied_pricing_rule_type: Mapped[str | None] = mapped_column(String(16))
    applied_pricing_rule_value: Mapped[float | None] = mapped_column(Float)
    applied_pricing_rule_basis: Mapped[str | None] = mapped_column(String(32))
    applied_discount_rule_type: Mapped[str | None] = mapped_column(String(16))
    applied_discount_rule_value: Mapped[float | None] = mapped_column(Float)
    applied_discount_rule_basis: Mapped[str | None] = mapped_column(String(32))
    booked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_provider_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    custom_fields: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)
    customer_order: Mapped[CustomerOrder] = relationship(back_populates="order_items")
    profiles: Mapped[list["ESimProfile"]] = relationship(back_populates="order_item")
    lifecycle_events: Mapped[list["ESimLifecycleEvent"]] = relationship(back_populates="order_item")
    payment_attempts: Mapped[list["PaymentAttempt"]] = relationship(back_populates="order_item")


class PaymentAttempt(TimeMixin, Base):
    __tablename__ = "payment_attempts"
    __table_args__ = (
        UniqueConstraint("transaction_id", name="uq_payment_attempts_transaction_id"),
        UniqueConstraint("provider", "provider_payment_id", name="uq_payment_attempts_provider_payment_id"),
        CheckConstraint(
            "(user_id IS NOT NULL) OR (admin_user_id IS NOT NULL)",
            name="ck_payment_attempts_has_owner",
        ),
        Index("ix_payment_attempts_customer_order_id", "customer_order_id"),
        Index("ix_payment_attempts_order_item_id", "order_item_id"),
        Index("ix_payment_attempts_admin_user_id", "admin_user_id"),
        Index("ix_payment_attempts_user_created", "user_id", "created_at"),
        Index("ix_payment_attempts_status_created", "status", "created_at"),
        Index("ix_payment_attempts_method_created", "payment_method", "created_at"),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=lambda: str(uuid.uuid4()))
    customer_order_id: Mapped[int | None] = mapped_column(
        ForeignKey("customer_orders.id", ondelete="SET NULL"),
        nullable=True,
    )
    order_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("order_items.id", ondelete="SET NULL"),
        nullable=True,
    )
    user_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("app_users.id", ondelete="SET NULL"),
        nullable=True,
    )
    admin_user_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("admin_users.id", ondelete="SET NULL"),
        nullable=True,
    )
    service_type: Mapped[str] = mapped_column(String(32), default="esim", nullable=False)
    payment_method: Mapped[str] = mapped_column(String(32), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency_code: Mapped[str] = mapped_column(String(8), nullable=False)
    provider_payment_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provider_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_user_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    transaction_id: Mapped[str] = mapped_column(String(255), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_payload: Mapped[dict[str, Any]] = mapped_column("metadata", _JSONB, default=dict, nullable=False)
    provider_request: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)
    provider_response: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    customer_order: Mapped[CustomerOrder | None] = relationship(back_populates="payment_attempts")
    order_item: Mapped[OrderItem | None] = relationship(back_populates="payment_attempts")
    admin_user: Mapped[AdminUser | None] = relationship(back_populates="payment_attempts")
    provider_events: Mapped[list["PaymentProviderEvent"]] = relationship(back_populates="payment_attempt")


class PaymentProviderEvent(Base):
    __tablename__ = "payment_provider_events"
    __table_args__ = (
        Index("ix_payment_provider_events_provider_event_id", "provider", "provider_event_id"),
        Index("ix_payment_provider_events_attempt_id", "payment_attempt_id"),
        Index("ix_payment_provider_events_processed_created", "processed", "created_at"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    payment_attempt_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("payment_attempts.id", ondelete="SET NULL"),
        nullable=True,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    provider_event_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    signature_valid: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)
    processed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    processing_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    payment_attempt: Mapped[PaymentAttempt | None] = relationship(back_populates="provider_events")


class ESimProfile(TimeMixin, Base):
    __tablename__ = "esim_profiles"
    __table_args__ = (
        Index("ix_esim_profiles_user_updated_created", "user_id", "updated_at", "created_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    order_item_id: Mapped[int | None] = mapped_column(ForeignKey("order_items.id", ondelete="SET NULL"), index=True)
    user_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False), ForeignKey("app_users.id", ondelete="SET NULL"), index=True)
    esim_tran_no: Mapped[str | None] = mapped_column(String(120), unique=True)
    iccid: Mapped[str | None] = mapped_column(String(120), unique=True)
    activation_code: Mapped[str | None] = mapped_column(Text)
    qr_code_url: Mapped[str | None] = mapped_column(Text)
    install_url: Mapped[str | None] = mapped_column(Text)
    provider_status: Mapped[str | None] = mapped_column(String(80))
    app_status: Mapped[str | None] = mapped_column(String(80), index=True)
    installed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    data_type: Mapped[str | None] = mapped_column(String(80))
    total_data_mb: Mapped[int | None] = mapped_column(Integer)
    used_data_mb: Mapped[int | None] = mapped_column(Integer)
    remaining_data_mb: Mapped[int | None] = mapped_column(Integer)
    validity_days: Mapped[int | None] = mapped_column(Integer)
    installed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    unsuspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_provider_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    custom_fields: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)
    order_item: Mapped[OrderItem | None] = relationship(back_populates="profiles")
    user: Mapped[AppUser | None] = relationship(back_populates="profiles")
    lifecycle_events: Mapped[list["ESimLifecycleEvent"]] = relationship(back_populates="profile")


@dataclass
class ProfileInventoryRow:
    id: int | str
    order_item_id: int | None
    user_id: str | None
    esim_tran_no: str | None
    iccid: str | None
    activation_code: str | None
    qr_code_url: str | None
    install_url: str | None
    provider_status: str | None
    app_status: str | None
    installed: bool
    total_data_mb: int | None
    used_data_mb: int | None
    remaining_data_mb: int | None
    validity_days: int | None
    installed_at: datetime | None
    activated_at: datetime | None
    expires_at: datetime | None
    created_at: datetime
    updated_at: datetime
    custom_fields: dict[str, Any]
    order_item: OrderItem | None = None


class ESimLifecycleEvent(TimeMixin, Base):
    __tablename__ = "esim_lifecycle_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    customer_order_id: Mapped[int | None] = mapped_column(ForeignKey("customer_orders.id", ondelete="SET NULL"), index=True)
    order_item_id: Mapped[int | None] = mapped_column(ForeignKey("order_items.id", ondelete="SET NULL"), index=True)
    profile_id: Mapped[int | None] = mapped_column(ForeignKey("esim_profiles.id", ondelete="SET NULL"), index=True)
    service_type: Mapped[str | None] = mapped_column(String(32), index=True)
    event_type: Mapped[str] = mapped_column(String(80), index=True)
    source: Mapped[str | None] = mapped_column(String(80))
    actor_type: Mapped[str | None] = mapped_column(String(32))
    actor_phone: Mapped[str | None] = mapped_column(String(64), index=True)
    platform_code: Mapped[str | None] = mapped_column(String(80))
    status_before: Mapped[str | None] = mapped_column(String(80))
    status_after: Mapped[str | None] = mapped_column(String(80))
    note: Mapped[str | None] = mapped_column(Text)
    event_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)
    customer_order: Mapped[CustomerOrder | None] = relationship(back_populates="lifecycle_events")
    order_item: Mapped[OrderItem | None] = relationship(back_populates="lifecycle_events")
    profile: Mapped[ESimProfile | None] = relationship(back_populates="lifecycle_events")


class AppUserTraveler(TimeMixin, Base):
    __tablename__ = "app_user_travelers"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("app_users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    relation: Mapped[str | None] = mapped_column(String(64))
    dob: Mapped[str | None] = mapped_column(String(32))
    custom_fields: Mapped[dict[str, Any]] = mapped_column(_JSONB, default=dict, nullable=False)


def create_database(database_url: str) -> sessionmaker[Session]:
    database_url = normalize_database_url(database_url)
    pool_class = _read_pool_class_env(default="auto")

    if database_url.startswith("sqlite"):
        connect_args = {"check_same_thread": False}
        engine_options: dict[str, Any] = {}
    else:
        connect_args = build_database_connect_args(database_url)
        is_supabase_pooler = _is_supabase_pooler_url(database_url)
        is_supabase_transaction_pooler = _is_supabase_transaction_pooler_url(database_url)
        is_supabase_session_pooler = _is_supabase_session_pooler_url(database_url)
        is_supabase_database = is_supabase_pooler
        use_null_pool = pool_class == "null"
        if use_null_pool:
            engine_options = {
                "poolclass": NullPool,
            }
        else:
            if is_supabase_session_pooler:
                # Session pooler keeps a connection sticky to a transaction.
                # We must use very few app-side connections to avoid stealing
                # capacity from Supabase's pool.
                default_pool_size = 1
                default_max_overflow = 0
            elif is_supabase_transaction_pooler:
                # Transaction pooler multiplexes — many backend connections
                # safely share few Postgres backends. Previous default was 2
                # which was MUCH too tight: with the detail-screen recover
                # poll (one connection ≤500ms) + pull-to-refresh
                # /usage/sync/my (another) + any admin work, the third
                # concurrent request blocked on pool checkout-timeout. That
                # was the recurring "backend froze" symptom. 8 + 4 overflow
                # gives 12 slots, still well under the pooler's tenant cap.
                default_pool_size = 8
                default_max_overflow = 4
            else:
                default_pool_size = 4
                default_max_overflow = 2
            default_pool_timeout = 10 if is_supabase_database else 15
            engine_options = {
                "pool_size": _read_int_env("DATABASE_POOL_SIZE", default_pool_size, minimum=1),
                "max_overflow": _read_int_env("DATABASE_MAX_OVERFLOW", default_max_overflow),
                "pool_timeout": _read_int_env("DATABASE_POOL_TIMEOUT_SECONDS", default_pool_timeout, minimum=1),
                "pool_recycle": _read_int_env("DATABASE_POOL_RECYCLE_SECONDS", 180, minimum=30),
                "pool_pre_ping": True,
                "pool_use_lifo": True,
            }
    engine = create_engine(database_url, future=True, connect_args=connect_args, **engine_options)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)


class SupabaseStore:
    def __init__(self, session: Session) -> None:
        self.session = session

    @staticmethod
    def _to_app_timezone(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=APP_TIMEZONE)
        return value.astimezone(APP_TIMEZONE)

    def _deactivate_previous_flagged_rows(
        self,
        *,
        model: Any,
        row: Any,
        flag_field: str,
        key_fields: list[str],
        new_start_field: str | None = None,
        previous_end_field: str | None = None,
    ) -> None:
        # Centralized policy: for admin configuration tables, one active/enabled row
        # should represent the current value for the same business key.
        if not bool(getattr(row, flag_field)):
            return
        filters = [getattr(model, key) == getattr(row, key) for key in key_fields]
        filters.extend(
            [
                getattr(model, flag_field).is_(True),
                getattr(model, "id") != row.id,
            ]
        )
        previous_rows = self.session.scalars(select(model).where(*filters)).all()
        new_start_at = (
            self._to_app_timezone(getattr(row, new_start_field))
            if new_start_field is not None
            else None
        )
        for previous in previous_rows:
            setattr(previous, flag_field, False)
            if previous_end_field is None or new_start_field is None or new_start_at is None:
                continue
            previous_end_at = self._to_app_timezone(getattr(previous, previous_end_field))
            if previous_end_at is None or previous_end_at > new_start_at:
                setattr(previous, previous_end_field, getattr(row, new_start_field))

    def _deactivate_matching_rows_without_insert(
        self,
        *,
        model: Any,
        flag_field: str,
        key_fields: list[str],
        payload: dict[str, Any],
        end_field: str | None = None,
        end_at: datetime | None = None,
    ) -> list[Any]:
        filters = [getattr(model, key) == payload.get(key) for key in key_fields]
        filters.append(getattr(model, flag_field).is_(True))
        rows = self.session.scalars(select(model).where(*filters)).all()
        if not rows:
            return []
        for row in rows:
            setattr(row, flag_field, False)
            if end_field is not None and end_at is not None:
                current_end = self._to_app_timezone(getattr(row, end_field))
                if current_end is None or current_end > end_at:
                    setattr(row, end_field, end_at)
        self.session.flush()
        rows.sort(key=lambda item: (item.created_at, item.id), reverse=True)
        return rows

    @staticmethod
    def _merge_json_dict(
        base: dict[str, Any] | None,
        incoming: dict[str, Any] | None,
    ) -> dict[str, Any]:
        merged = dict(base or {})
        merged.update(incoming or {})
        return merged

    @staticmethod
    def _custom_int(custom_fields: dict[str, Any] | None, keys: tuple[str, ...]) -> int | None:
        if not isinstance(custom_fields, dict):
            return None
        for key in keys:
            parsed = parse_provider_int(custom_fields.get(key))
            if parsed is not None:
                return parsed
        return None

    def _resolve_validity_days(
        self,
        *,
        profile_custom_fields: dict[str, Any] | None,
        order_item_custom_fields: dict[str, Any] | None,
        order_request: dict[str, Any] | None = None,
    ) -> int | None:
        validity_keys = (
            "validityDays",
            "validity_days",
            "bundleValidityDays",
            "bundle_validity_days",
            "durationDays",
            "duration_days",
            "totalDuration",
        )
        validity_days = self._custom_int(profile_custom_fields, validity_keys)
        if validity_days is None:
            validity_days = self._custom_int(order_item_custom_fields, validity_keys)
        if validity_days is None and isinstance(order_request, dict):
            package_info = (order_request.get("packageInfoList") or [{}])[0]
            validity_days = parse_provider_int(package_info.get("periodNum"))
        if validity_days is not None and validity_days > 0:
            return int(validity_days)
        return None

    def _resolve_support_topup_type(
        self,
        *,
        profile_custom_fields: dict[str, Any] | None,
        order_item_custom_fields: dict[str, Any] | None,
    ) -> int:
        keys = (
            "supportTopUpType",
            "support_top_up_type",
            "topupSupportType",
            "topUpType",
        )
        value = self._custom_int(profile_custom_fields, keys)
        if value is None:
            value = self._custom_int(order_item_custom_fields, keys)
        if value is None:
            return 0
        return max(int(value), 0)

    def _build_order_item_checkout_snapshot(
        self,
        *,
        order_request: dict[str, Any],
        provider_response: dict[str, Any],
        order_item: OrderItem,
    ) -> dict[str, Any]:
        provider_obj = provider_response.get("obj") or {}
        package_info = (order_request.get("packageInfoList") or [{}])[0]
        return {
            "transactionId": order_request.get("transactionId") or order_item.provider_transaction_id,
            "providerOrderNo": provider_obj.get("orderNo") or order_item.provider_order_no,
            "providerTransactionId": provider_obj.get("transactionId") or order_item.provider_transaction_id,
            "packageInfo": package_info,
            "orderRequest": order_request,
            "providerResponse": provider_response,
        }

    def _build_order_item_package_metadata(self, order_item: OrderItem) -> dict[str, Any]:
        return {
            "packageCode": order_item.package_code,
            "packageSlug": order_item.package_slug,
            "packageName": order_item.package_name,
            "countryCode": order_item.country_code,
            "countryName": order_item.country_name,
        }

    @staticmethod
    def _coerce_datetime(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.replace(tzinfo=APP_TIMEZONE)
        if isinstance(value, str):
            return parse_provider_datetime(value)
        return None

    @staticmethod
    def _coerce_bool(value: Any, *, default: bool = False) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        lowered = str(value).strip().lower()
        if lowered in {"true", "1", "yes", "y", "on"}:
            return True
        if lowered in {"false", "0", "no", "n", "off"}:
            return False
        return default

    def _build_fallback_profile_inventory_row(self, *, order_item: OrderItem) -> ProfileInventoryRow:
        custom_fields = dict(order_item.custom_fields or {})
        package_metadata = custom_fields.get("packageMetadata")
        if not isinstance(package_metadata, dict):
            package_metadata = self._build_order_item_package_metadata(order_item)
        custom_fields["packageMetadata"] = package_metadata
        if "checkoutSnapshot" not in custom_fields:
            custom_fields["checkoutSnapshot"] = None

        customer_order = order_item.customer_order
        status_value = order_item.item_status or (customer_order.order_status if customer_order is not None else None) or "BOOKED"
        installed_raw: Any = None
        for candidate_key in ("installed", "isInstalled", "installedFlag"):
            if candidate_key in custom_fields:
                installed_raw = custom_fields.get(candidate_key)
                break
        installed = self._coerce_bool(installed_raw)
        installed_at = self._coerce_datetime(custom_fields.get("installedAt") or custom_fields.get("installed_at"))
        activated_at = self._coerce_datetime(custom_fields.get("activatedAt") or custom_fields.get("activated_at"))
        expires_at = self._coerce_datetime(custom_fields.get("expiresAt") or custom_fields.get("expires_at"))
        validity_days = self._resolve_validity_days(
            profile_custom_fields=custom_fields,
            order_item_custom_fields=custom_fields,
        )
        return ProfileInventoryRow(
            id=f"fallback-{order_item.id}",
            order_item_id=order_item.id,
            user_id=customer_order.user_id if customer_order is not None else None,
            esim_tran_no=(custom_fields.get("esimTranNo") or custom_fields.get("esim_tran_no")),
            iccid=(custom_fields.get("iccid") or custom_fields.get("ICCID")),
            activation_code=(custom_fields.get("activationCode") or custom_fields.get("activation_code")),
            qr_code_url=(custom_fields.get("qrCodeUrl") or custom_fields.get("qr_code_url")),
            install_url=(custom_fields.get("installUrl") or custom_fields.get("install_url")),
            provider_status=order_item.provider_status,
            app_status=status_value,
            installed=installed,
            total_data_mb=self._custom_int(custom_fields, ("packageDataMb", "totalDataMb", "total_data_mb")),
            used_data_mb=self._custom_int(custom_fields, ("usedDataMb", "used_data_mb")),
            remaining_data_mb=self._custom_int(custom_fields, ("remainingDataMb", "remaining_data_mb")),
            validity_days=validity_days,
            installed_at=installed_at,
            activated_at=activated_at,
            expires_at=expires_at,
            created_at=order_item.booked_at or order_item.created_at,
            updated_at=order_item.updated_at,
            custom_fields=custom_fields,
            order_item=order_item,
        )

    def ensure_user(
        self,
        *,
        phone: str,
        name: str,
        email: str | None = None,
        password_hash: str | None = None,
        status: str = "active",
        is_loyalty: bool = False,
        notes: str | None = None,
        blocked_at: datetime | None = None,
        deleted_at: datetime | None = None,
        last_login_at: datetime | None = None,
    ) -> AppUser:
        normalized_phone = normalize_phone(phone)
        user = self.session.scalar(select(AppUser).where(AppUser.phone.in_(phone_lookup_candidates(phone))))
        if user is None:
            user = AppUser(phone=normalized_phone, name=name)
            self.session.add(user)
        user.phone = normalized_phone
        user.name = name
        user.email = email
        if password_hash is not None:
            user.password_hash = password_hash
        user.status = status
        user.is_loyalty = is_loyalty
        user.notes = notes
        user.blocked_at = blocked_at
        user.deleted_at = deleted_at
        user.last_login_at = last_login_at
        self.session.flush()
        return user

    @staticmethod
    def _normalize_payment_status(status: str) -> str:
        normalized = status.strip().lower()
        if normalized == "cancelled":
            return "canceled"
        return normalized

    @staticmethod
    def _is_payment_terminal_status(status: str) -> bool:
        return status in {"paid", "failed", "canceled", "expired", "refunded"}

    def get_payment_attempt_by_id(
        self,
        payment_attempt_id: str,
        *,
        for_update: bool = False,
    ) -> PaymentAttempt | None:
        query = select(PaymentAttempt).where(PaymentAttempt.id == payment_attempt_id)
        if for_update:
            query = query.with_for_update()
        return self.session.scalar(query)

    def get_payment_attempt_by_transaction_id(
        self,
        transaction_id: str,
        *,
        for_update: bool = False,
    ) -> PaymentAttempt | None:
        query = select(PaymentAttempt).where(PaymentAttempt.transaction_id == transaction_id)
        if for_update:
            query = query.with_for_update()
        return self.session.scalar(query)

    def get_payment_attempt_by_provider_payment_id(
        self,
        *,
        provider: str | None,
        provider_payment_id: str,
        for_update: bool = False,
    ) -> PaymentAttempt | None:
        query = select(PaymentAttempt).where(PaymentAttempt.provider_payment_id == provider_payment_id)
        if provider is not None:
            query = query.where(PaymentAttempt.provider == provider)
        if for_update:
            query = query.with_for_update()
        return self.session.scalar(query)

    def get_payment_attempt_by_any_reference(self, reference: str) -> PaymentAttempt | None:
        row = self.get_payment_attempt_by_id(reference)
        if row is not None:
            return row
        row = self.session.scalar(select(PaymentAttempt).where(PaymentAttempt.provider_payment_id == reference))
        if row is not None:
            return row
        row = self.session.scalar(select(PaymentAttempt).where(PaymentAttempt.transaction_id == reference))
        if row is not None:
            return row
        return None

    def create_payment_attempt(
        self,
        *,
        transaction_id: str,
        payment_method: str = "fib",
        provider: str | None = "fib",
        customer_order_id: int | None = None,
        provider_payment_id: str | None = None,
        provider_reference: str | None = None,
        external_user_ref: str | None = None,
        status: str = "pending",
        amount_minor: int = 0,
        currency_code: str = "IQD",
        user_id: str | None = None,
        admin_user_id: str | None = None,
        service_type: str = "esim",
        order_item_id: int | None = None,
        idempotency_key: str | None = None,
        failure_reason: str | None = None,
        metadata: dict[str, Any] | None = None,
        provider_request: dict[str, Any] | None = None,
        provider_response: dict[str, Any] | None = None,
        paid_at: datetime | None = None,
        failed_at: datetime | None = None,
        canceled_at: datetime | None = None,
    ) -> PaymentAttempt:
        normalized_status = self._normalize_payment_status(status)
        row = PaymentAttempt(
            customer_order_id=customer_order_id,
            order_item_id=order_item_id,
            user_id=user_id,
            admin_user_id=admin_user_id,
            service_type=service_type,
            payment_method=payment_method.strip().lower(),
            provider=provider.strip().lower() if provider else None,
            status=normalized_status,
            amount_minor=amount_minor,
            currency_code=currency_code.strip().upper(),
            provider_payment_id=provider_payment_id,
            provider_reference=provider_reference,
            external_user_ref=external_user_ref,
            transaction_id=transaction_id,
            idempotency_key=idempotency_key,
            failure_reason=failure_reason,
            metadata_payload=metadata or {},
            provider_request=provider_request or {},
            provider_response=provider_response or {},
            paid_at=paid_at,
            failed_at=failed_at,
            canceled_at=canceled_at,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def update_payment_attempt(
        self,
        row: PaymentAttempt,
        *,
        status: str | None = None,
        customer_order_id: int | None = None,
        order_item_id: int | None = None,
        provider: str | None = None,
        provider_payment_id: str | None = None,
        provider_reference: str | None = None,
        external_user_ref: str | None = None,
        user_id: str | None = None,
        admin_user_id: str | None = None,
        idempotency_key: str | None = None,
        failure_reason: str | None = None,
        metadata: dict[str, Any] | None = None,
        provider_request: dict[str, Any] | None = None,
        provider_response: dict[str, Any] | None = None,
        merge_provider_response: bool = True,
        paid_at: datetime | None = None,
        failed_at: datetime | None = None,
        canceled_at: datetime | None = None,
    ) -> PaymentAttempt:
        if status is not None:
            row.status = self._normalize_payment_status(status)
        if customer_order_id is not None:
            row.customer_order_id = customer_order_id
        if order_item_id is not None:
            row.order_item_id = order_item_id
        if provider is not None:
            row.provider = provider.strip().lower() if provider else None
        if provider_payment_id and not row.provider_payment_id:
            row.provider_payment_id = provider_payment_id
        if provider_reference is not None:
            row.provider_reference = provider_reference
        if external_user_ref is not None:
            row.external_user_ref = external_user_ref
        if user_id is not None:
            row.user_id = user_id
        if admin_user_id is not None:
            row.admin_user_id = admin_user_id
        if idempotency_key is not None:
            row.idempotency_key = idempotency_key
        if failure_reason is not None:
            row.failure_reason = failure_reason
        if metadata is not None:
            row.metadata_payload = metadata
        if provider_request is not None:
            row.provider_request = provider_request
        if provider_response is not None:
            if merge_provider_response:
                row.provider_response = self._merge_json_dict(row.provider_response, provider_response)
            else:
                row.provider_response = provider_response
        if row.status == "paid":
            row.paid_at = paid_at or row.paid_at or utcnow()
        if row.status == "failed":
            row.failed_at = failed_at or row.failed_at or utcnow()
        if row.status == "canceled":
            row.canceled_at = canceled_at or row.canceled_at or utcnow()
        self.session.flush()
        return row

    def apply_payment_status_transition(
        self,
        row: PaymentAttempt,
        *,
        new_status: str,
        failure_reason: str | None = None,
        paid_at: datetime | None = None,
        failed_at: datetime | None = None,
        canceled_at: datetime | None = None,
    ) -> bool:
        normalized_new = self._normalize_payment_status(new_status)
        current = self._normalize_payment_status(row.status)
        if current == normalized_new:
            return False
        if self._is_payment_terminal_status(current):
            # Allow paid -> refunded only, otherwise keep terminal state.
            if not (current == "paid" and normalized_new == "refunded"):
                return False
        row.status = normalized_new
        if normalized_new == "paid":
            row.paid_at = paid_at or row.paid_at or utcnow()
        elif normalized_new == "failed":
            row.failed_at = failed_at or row.failed_at or utcnow()
            if failure_reason:
                row.failure_reason = failure_reason
        elif normalized_new == "canceled":
            row.canceled_at = canceled_at or row.canceled_at or utcnow()
        self.session.flush()
        return True

    def link_payment_attempt_to_order(
        self,
        *,
        payment_attempt: PaymentAttempt,
        customer_order: CustomerOrder,
        order_item: OrderItem,
    ) -> PaymentAttempt:
        payment_attempt.customer_order_id = customer_order.id
        payment_attempt.order_item_id = order_item.id
        payment_attempt.user_id = customer_order.user_id
        if customer_order.currency_code and not payment_attempt.currency_code:
            payment_attempt.currency_code = customer_order.currency_code
        self.session.flush()
        return payment_attempt

    def get_payment_provider_event_by_id(self, event_id: int) -> PaymentProviderEvent | None:
        return self.session.scalar(
            select(PaymentProviderEvent).where(PaymentProviderEvent.id == event_id)
        )

    def get_payment_provider_event(
        self,
        *,
        provider: str,
        provider_event_id: str,
    ) -> PaymentProviderEvent | None:
        return self.session.scalar(
            select(PaymentProviderEvent).where(
                PaymentProviderEvent.provider == provider,
                PaymentProviderEvent.provider_event_id == provider_event_id,
            )
        )

    def create_payment_provider_event(
        self,
        *,
        provider: str,
        event_type: str,
        raw_payload: dict[str, Any],
        payment_attempt_id: str | None = None,
        provider_event_id: str | None = None,
        signature_valid: bool | None = None,
        processed: bool = False,
        processing_error: str | None = None,
    ) -> PaymentProviderEvent:
        event = PaymentProviderEvent(
            payment_attempt_id=payment_attempt_id,
            provider=provider,
            event_type=event_type,
            provider_event_id=provider_event_id,
            signature_valid=signature_valid,
            raw_payload=raw_payload,
            processed=processed,
            processing_error=processing_error,
        )
        self.session.add(event)
        self.session.flush()
        return event

    def mark_payment_provider_event_processed(
        self,
        event: PaymentProviderEvent,
        *,
        processed: bool,
        processing_error: str | None = None,
        payment_attempt_id: str | None = None,
    ) -> PaymentProviderEvent:
        event.processed = processed
        event.processing_error = processing_error
        if payment_attempt_id is not None:
            event.payment_attempt_id = payment_attempt_id
        self.session.flush()
        return event

    def upsert_push_device(
        self,
        *,
        user_id: str | None = None,
        admin_user_id: str | None = None,
        token: str,
        platform: str,
        device_id: str | None = None,
        app_version: str | None = None,
        locale: str | None = None,
        timezone_name: str | None = None,
        custom_fields: dict[str, Any] | None = None,
    ) -> PushDevice:
        has_user_owner = bool(user_id)
        has_admin_owner = bool(admin_user_id)
        if has_user_owner and has_admin_owner:
            raise ValueError("Push device cannot be owned by both user and admin.")
        normalized_token = str(token or "").strip()
        if not normalized_token:
            raise ValueError("Push token is required.")
        normalized_platform = str(platform or "").strip().lower()
        if normalized_platform not in {"ios", "android", "web"}:
            raise ValueError("Push platform must be one of: ios, android, web.")

        row = self.session.scalar(select(PushDevice).where(PushDevice.token == normalized_token))
        if row is None:
            row = PushDevice(token=normalized_token, platform=normalized_platform)
            self.session.add(row)
        row.user_id = user_id
        row.admin_user_id = admin_user_id
        row.token = normalized_token
        row.platform = normalized_platform
        row.device_id = str(device_id or "").strip() or None
        row.app_version = str(app_version or "").strip() or None
        row.locale = str(locale or "").strip() or None
        row.timezone_name = str(timezone_name or "").strip() or None
        row.active = True
        row.last_seen_at = utcnow()
        row.custom_fields = custom_fields or {}
        self.session.flush()
        return row

    def deactivate_push_devices(
        self,
        *,
        user_id: str | None = None,
        admin_user_id: str | None = None,
        token: str | None = None,
        device_id: str | None = None,
    ) -> int:
        has_user_owner = bool(user_id)
        has_admin_owner = bool(admin_user_id)
        if not has_user_owner and not has_admin_owner:
            raise ValueError("Push device deactivation requires at least one subject owner.")
        if has_user_owner and has_admin_owner:
            raise ValueError("Push device deactivation requires exactly one subject owner.")
        filters = [PushDevice.active.is_(True)]
        if user_id is not None:
            filters.append(PushDevice.user_id == user_id)
        if admin_user_id is not None:
            filters.append(PushDevice.admin_user_id == admin_user_id)
        if token:
            filters.append(PushDevice.token == str(token).strip())
        if device_id:
            filters.append(PushDevice.device_id == str(device_id).strip())
        rows = self.session.scalars(select(PushDevice).where(*filters)).all()
        for row in rows:
            row.active = False
            row.last_seen_at = utcnow()
        self.session.flush()
        return len(rows)

    def deactivate_push_devices_public(
        self,
        *,
        token: str | None = None,
        device_id: str | None = None,
    ) -> int:
        if not token and not device_id:
            raise ValueError("Either token or deviceId is required")
        filters = [
            PushDevice.active.is_(True),
            PushDevice.user_id.is_(None),
            PushDevice.admin_user_id.is_(None),
        ]
        if token:
            filters.append(PushDevice.token == str(token).strip())
        if device_id:
            filters.append(PushDevice.device_id == str(device_id).strip())
        rows = self.session.scalars(select(PushDevice).where(*filters)).all()
        for row in rows:
            row.active = False
            row.last_seen_at = utcnow()
        self.session.flush()
        return len(rows)

    def deactivate_push_devices_by_tokens(self, tokens: list[str]) -> int:
        normalized = [str(item).strip() for item in tokens if str(item or "").strip()]
        if not normalized:
            return 0
        rows = self.session.scalars(select(PushDevice).where(PushDevice.token.in_(normalized))).all()
        for row in rows:
            row.active = False
            row.last_seen_at = utcnow()
        self.session.flush()
        return len(rows)

    def _stale_anonymous_push_device_filters(self, *, older_than_days: int, now: datetime | None = None) -> list[Any]:
        """Rows owned by nobody (no user, no admin) that have not been seen since
        the cutoff. Owned devices are NEVER matched — they belong to a real
        account and re-register on their own cadence."""
        cutoff = (now or utcnow()) - timedelta(days=older_than_days)
        return [
            PushDevice.user_id.is_(None),
            PushDevice.admin_user_id.is_(None),
            PushDevice.last_seen_at < cutoff,
        ]

    def count_stale_anonymous_push_devices(self, *, older_than_days: int, now: datetime | None = None) -> int:
        if older_than_days <= 0:
            return 0
        filters = self._stale_anonymous_push_device_filters(older_than_days=older_than_days, now=now)
        return int(
            self.session.scalar(select(func.count()).select_from(PushDevice).where(*filters)) or 0
        )

    def delete_stale_anonymous_push_devices(self, *, older_than_days: int, now: datetime | None = None) -> int:
        """Hard-delete stale anonymous push devices (DB housekeeping). Returns the
        number of rows removed. Guarded: a non-positive retention window deletes
        nothing. Caller owns the commit."""
        if older_than_days <= 0:
            return 0
        filters = self._stale_anonymous_push_device_filters(older_than_days=older_than_days, now=now)
        result = self.session.execute(delete(PushDevice).where(*filters))
        self.session.flush()
        return int(result.rowcount or 0)

    def list_push_devices_for_user(
        self,
        *,
        user_id: str,
        active_only: bool = True,
        limit: int = 100,
        offset: int = 0,
    ) -> list[PushDevice]:
        effective_limit = max(1, min(limit, 500))
        effective_offset = max(0, offset)
        query = select(PushDevice).where(PushDevice.user_id == user_id)
        if active_only:
            query = query.where(PushDevice.active.is_(True))
        return self.session.scalars(
            query.order_by(PushDevice.updated_at.desc()).offset(effective_offset).limit(effective_limit)
        ).all()

    def list_push_tokens(
        self,
        *,
        user_ids: list[str] | None = None,
        active_only: bool = True,
        include_admin: bool = False,
        limit: int = 10000,
    ) -> list[str]:
        effective_limit = max(1, min(limit, 20000))
        query = select(PushDevice)
        if active_only:
            query = query.where(PushDevice.active.is_(True))
        if not include_admin:
            query = query.where(PushDevice.user_id.is_not(None))
        if user_ids:
            cleaned_user_ids = [str(item).strip() for item in user_ids if str(item).strip()]
            if cleaned_user_ids:
                query = query.where(PushDevice.user_id.in_(cleaned_user_ids))
        rows = self.session.scalars(query.limit(effective_limit)).all()
        unique_tokens: list[str] = []
        seen: set[str] = set()
        for row in rows:
            token = row.token
            if token in seen:
                continue
            seen.add(token)
            unique_tokens.append(token)
        return unique_tokens

    def list_admin_push_tokens(
        self,
        *,
        active_only: bool = True,
        limit: int = 10000,
    ) -> list[str]:
        effective_limit = max(1, min(limit, 20000))
        query = select(PushDevice).where(PushDevice.admin_user_id.is_not(None))
        if active_only:
            query = query.where(PushDevice.active.is_(True))
        rows = self.session.scalars(query.limit(effective_limit)).all()
        unique_tokens: list[str] = []
        seen: set[str] = set()
        for row in rows:
            token = row.token
            if token in seen:
                continue
            seen.add(token)
            unique_tokens.append(token)
        return unique_tokens

    def list_non_admin_push_tokens(
        self,
        *,
        active_only: bool = True,
        limit: int = 10000,
    ) -> list[str]:
        effective_limit = max(1, min(limit, 20000))
        query = select(PushDevice).where(PushDevice.admin_user_id.is_(None))
        if active_only:
            query = query.where(PushDevice.active.is_(True))
        rows = self.session.scalars(query.limit(effective_limit)).all()
        unique_tokens: list[str] = []
        seen: set[str] = set()
        for row in rows:
            token = row.token
            if token in seen:
                continue
            seen.add(token)
            unique_tokens.append(token)
        return unique_tokens

    def list_all_push_tokens(
        self,
        *,
        active_only: bool = True,
        limit: int = 10000,
    ) -> list[str]:
        effective_limit = max(1, min(limit, 20000))
        # Respect AppUser.notifications_enabled for the broadcast audience: a
        # user who turned notifications off in profile should not receive bulk
        # pushes. Anonymous devices (user_id IS NULL) are kept — they registered
        # explicitly and have no other opt-out surface.
        query = (
            select(PushDevice)
            .outerjoin(AppUser, AppUser.id == PushDevice.user_id)
            .where(
                or_(
                    PushDevice.user_id.is_(None),
                    AppUser.notifications_enabled.is_(True),
                )
            )
        )
        if active_only:
            query = query.where(PushDevice.active.is_(True))
        rows = self.session.scalars(query.limit(effective_limit)).all()
        unique_tokens: list[str] = []
        seen: set[str] = set()
        for row in rows:
            token = row.token
            if token in seen:
                continue
            seen.add(token)
            unique_tokens.append(token)
        return unique_tokens

    def count_active_push_tokens(self, *, subject_type: str) -> int:
        normalized_subject_type = str(subject_type or "").strip().lower()
        query = select(func.count(PushDevice.id)).where(PushDevice.active.is_(True))
        if normalized_subject_type == "user":
            query = query.where(PushDevice.user_id.is_not(None))
        elif normalized_subject_type == "admin":
            query = query.where(PushDevice.admin_user_id.is_not(None))
        else:
            raise ValueError("subject_type must be either 'user' or 'admin'")
        return int(self.session.scalar(query) or 0)

    def count_push_tokens_by_platform(self, *, tokens: list[str]) -> dict[str, int]:
        normalized_tokens = [str(item).strip() for item in tokens if str(item or "").strip()]
        counts = {"ios": 0, "android": 0, "web": 0}
        if not normalized_tokens:
            return counts
        rows = self.session.scalars(select(PushDevice).where(PushDevice.token.in_(normalized_tokens))).all()
        seen: set[str] = set()
        for row in rows:
            token = str(row.token or "").strip()
            if not token or token in seen:
                continue
            seen.add(token)
            platform = str(row.platform or "").strip().lower()
            if platform in counts:
                counts[platform] += 1
        return counts

    def summarize_push_tokens(self, *, tokens: list[str]) -> dict[str, Any]:
        normalized_tokens = [str(item).strip() for item in tokens if str(item or "").strip()]
        summary = {
            "platformCounts": {"ios": 0, "android": 0, "web": 0},
            "ownerCounts": {"user": 0, "admin": 0, "anonymous": 0},
            "tokenPrefixes": [],
        }
        if not normalized_tokens:
            return summary
        rows = self.session.scalars(select(PushDevice).where(PushDevice.token.in_(normalized_tokens))).all()
        seen: set[str] = set()
        for row in rows:
            token = str(row.token or "").strip()
            if not token or token in seen:
                continue
            seen.add(token)
            platform = str(row.platform or "").strip().lower()
            if platform in summary["platformCounts"]:
                summary["platformCounts"][platform] += 1
            if row.user_id is not None:
                summary["ownerCounts"]["user"] += 1
            elif row.admin_user_id is not None:
                summary["ownerCounts"]["admin"] += 1
            else:
                summary["ownerCounts"]["anonymous"] += 1
            summary["tokenPrefixes"].append(self._token_prefix(token))
        summary["tokenPrefixes"].sort()
        return summary

    def get_push_device_languages(
        self,
        *,
        tokens: list[str],
    ) -> dict[str, tuple[str | None, str | None]]:
        """Return {token: (device.locale, user.preferred_language)} for the given tokens.

        Used at send time to fan a localized push out by language. Tokens with no
        device row or no resolvable user fall back to (None, None) in the result,
        which the caller resolves to the default language.
        """
        cleaned = [str(item).strip() for item in tokens if str(item or "").strip()]
        if not cleaned:
            return {}
        rows = self.session.execute(
            select(PushDevice.token, PushDevice.locale, AppUser.preferred_language)
            .outerjoin(AppUser, AppUser.id == PushDevice.user_id)
            .where(PushDevice.token.in_(cleaned))
        ).all()
        out: dict[str, tuple[str | None, str | None]] = {}
        for token, device_locale, user_pref in rows:
            key = str(token or "").strip()
            if not key:
                continue
            out[key] = (
                str(device_locale).strip() if device_locale else None,
                str(user_pref).strip() if user_pref else None,
            )
        return out

    def list_push_user_ids_for_audience(
        self,
        *,
        audience: str,
        limit: int = 20000,
    ) -> list[str]:
        normalized_audience = str(audience or "").strip().lower()
        effective_limit = max(1, min(limit, 50000))
        if normalized_audience not in {"authenticated", "loyalty", "active_esim"}:
            return []

        active_user_filters = [
            AppUser.status == "active",
            AppUser.deleted_at.is_(None),
            AppUser.blocked_at.is_(None),
            AppUser.notifications_enabled.is_(True),
        ]
        query = select(AppUser.id).where(*active_user_filters)
        if normalized_audience == "loyalty":
            query = query.where(AppUser.is_loyalty.is_(True))
        elif normalized_audience == "active_esim":
            active_profile_statuses = {"active", "installed", "suspended"}
            query = (
                query.join(ESimProfile, ESimProfile.user_id == AppUser.id)
                .where(
                    or_(
                        func.lower(ESimProfile.app_status).in_(active_profile_statuses),
                        and_(
                            ESimProfile.installed.is_(True),
                            ESimProfile.canceled_at.is_(None),
                            ESimProfile.refunded_at.is_(None),
                            ESimProfile.revoked_at.is_(None),
                        ),
                    ),
                    or_(ESimProfile.expires_at.is_(None), ESimProfile.expires_at > utcnow()),
                )
                .distinct()
            )
        user_ids = self.session.scalars(query.limit(effective_limit)).all()
        return [str(item) for item in user_ids if str(item).strip()]

    def list_push_tokens_for_audience(
        self,
        *,
        audience: str,
        limit: int = 10000,
    ) -> tuple[list[str], list[str]]:
        normalized_audience = str(audience or "").strip().lower()
        if normalized_audience == "all":
            return self.list_all_push_tokens(active_only=True, limit=limit), []
        if normalized_audience == "admins":
            return self.list_admin_push_tokens(active_only=True, limit=limit), []
        if normalized_audience == "all_devices":
            return self.list_all_push_tokens(active_only=True, limit=limit), []
        user_ids = self.list_push_user_ids_for_audience(audience=normalized_audience, limit=limit * 2)
        tokens = self.list_push_tokens(user_ids=user_ids, active_only=True, limit=limit)
        return tokens, user_ids

    def get_push_notification_summary(self) -> dict[str, Any]:
        active_user_filters = [
            AppUser.status == "active",
            AppUser.deleted_at.is_(None),
            AppUser.blocked_at.is_(None),
        ]
        total_devices = int(
            self.session.scalar(select(func.count(PushDevice.id)))
            or 0
        )
        enabled_devices = int(
            self.session.scalar(select(func.count(PushDevice.id)).where(PushDevice.active.is_(True)))
            or 0
        )
        authenticated_devices = int(
            self.session.scalar(
                select(func.count(PushDevice.id))
                .select_from(PushDevice)
                .join(AppUser, PushDevice.user_id == AppUser.id)
                .where(PushDevice.active.is_(True), *active_user_filters)
            )
            or 0
        )
        loyalty_devices = int(
            self.session.scalar(
                select(func.count(PushDevice.id))
                .select_from(PushDevice)
                .join(AppUser, PushDevice.user_id == AppUser.id)
                .where(PushDevice.active.is_(True), *active_user_filters, AppUser.is_loyalty.is_(True))
            )
            or 0
        )
        active_profile_statuses = {"active", "installed", "suspended"}
        active_esim_devices = int(
            self.session.scalar(
                select(func.count(func.distinct(PushDevice.id)))
                .select_from(PushDevice)
                .join(AppUser, PushDevice.user_id == AppUser.id)
                .join(ESimProfile, ESimProfile.user_id == AppUser.id)
                .where(
                    PushDevice.active.is_(True),
                    *active_user_filters,
                    or_(
                        func.lower(ESimProfile.app_status).in_(active_profile_statuses),
                        and_(
                            ESimProfile.installed.is_(True),
                            ESimProfile.canceled_at.is_(None),
                            ESimProfile.refunded_at.is_(None),
                            ESimProfile.revoked_at.is_(None),
                        ),
                    ),
                    or_(ESimProfile.expires_at.is_(None), ESimProfile.expires_at > utcnow()),
                )
            )
            or 0
        )
        ios_devices = int(
            self.session.scalar(
                select(func.count(PushDevice.id)).where(
                    PushDevice.active.is_(True),
                    PushDevice.platform == "ios",
                )
            )
            or 0
        )
        android_devices = int(
            self.session.scalar(
                select(func.count(PushDevice.id)).where(
                    PushDevice.active.is_(True),
                    PushDevice.platform == "android",
                )
            )
            or 0
        )
        last_campaign = self.session.scalar(
            select(PushNotification).order_by(PushNotification.created_at.desc()).limit(1)
        )
        return {
            "totalDevices": total_devices,
            "enabledDevices": enabled_devices,
            "authenticatedDevices": authenticated_devices,
            "loyaltyDevices": loyalty_devices,
            "activeEsimDevices": active_esim_devices,
            "iosDevices": ios_devices,
            "androidDevices": android_devices,
            "lastCampaign": last_campaign,
        }

    @staticmethod
    def _token_prefix(token: str, *, size: int = 8) -> str:
        clean = str(token or "").strip()
        if not clean:
            return ""
        prefix = clean[:size]
        if len(clean) <= size:
            return prefix
        return f"{prefix}..."

    def get_push_devices_diagnostics(self, *, sample_limit: int = 10) -> dict[str, Any]:
        limit = max(1, min(sample_limit, 50))
        total_push_devices = int(self.session.scalar(select(func.count(PushDevice.id))) or 0)
        active_push_devices = int(
            self.session.scalar(select(func.count(PushDevice.id)).where(PushDevice.active.is_(True))) or 0
        )
        active_push_devices_with_token = int(
            self.session.scalar(
                select(func.count(PushDevice.id)).where(
                    PushDevice.active.is_(True),
                    PushDevice.token.is_not(None),
                    PushDevice.token != "",
                )
            )
            or 0
        )
        active_ios_devices = int(
            self.session.scalar(
                select(func.count(PushDevice.id)).where(
                    PushDevice.active.is_(True),
                    PushDevice.platform == "ios",
                )
            )
            or 0
        )
        active_android_devices = int(
            self.session.scalar(
                select(func.count(PushDevice.id)).where(
                    PushDevice.active.is_(True),
                    PushDevice.platform == "android",
                )
            )
            or 0
        )
        active_with_user_id = int(
            self.session.scalar(
                select(func.count(PushDevice.id)).where(
                    PushDevice.active.is_(True),
                    PushDevice.user_id.is_not(None),
                )
            )
            or 0
        )
        active_without_user_id = int(
            self.session.scalar(
                select(func.count(PushDevice.id)).where(
                    PushDevice.active.is_(True),
                    PushDevice.user_id.is_(None),
                )
            )
            or 0
        )
        active_with_admin_user_id = int(
            self.session.scalar(
                select(func.count(PushDevice.id)).where(
                    PushDevice.active.is_(True),
                    PushDevice.admin_user_id.is_not(None),
                )
            )
            or 0
        )
        active_anonymous_devices = int(
            self.session.scalar(
                select(func.count(PushDevice.id)).where(
                    PushDevice.active.is_(True),
                    PushDevice.user_id.is_(None),
                    PushDevice.admin_user_id.is_(None),
                )
            )
            or 0
        )
        latest_rows = self.session.scalars(
            select(PushDevice).order_by(PushDevice.updated_at.desc()).limit(limit)
        ).all()
        sample_latest_devices = [
            {
                "id": row.id,
                "platform": row.platform,
                "active": row.active,
                "tokenPrefix": self._token_prefix(row.token),
                "userId": row.user_id,
                "adminUserId": row.admin_user_id,
                "subjectType": (
                    "user"
                    if row.user_id is not None
                    else "admin"
                    if row.admin_user_id is not None
                    else str((row.custom_fields or {}).get("subjectType") or "anonymous").strip().lower()
                ),
                "updatedAt": row.updated_at,
            }
            for row in latest_rows
        ]
        return {
            "totalPushDevices": total_push_devices,
            "activePushDevices": active_push_devices,
            "activePushDevicesWithToken": active_push_devices_with_token,
            "activePushDevicesByPlatform": {
                "ios": active_ios_devices,
                "android": active_android_devices,
            },
            "activePushDevicesWithUserId": active_with_user_id,
            "activePushDevicesWithoutUserId": active_without_user_id,
            "activePushDevicesWithAdminUserId": active_with_admin_user_id,
            "activeAnonymousPushDevices": active_anonymous_devices,
            "sampleLatestDevices": sample_latest_devices,
        }

    def create_push_notification(
        self,
        *,
        recipient_scope: str,
        title: str,
        body: str,
        provider: str,
        channel_id: str,
        image_url: str | None = None,
        sent_by_admin_id: str | None = None,
        target_user_ids: list[str] | None = None,
        data_payload: dict[str, Any] | None = None,
        provider_response: dict[str, Any] | None = None,
        status: str = "queued",
    ) -> PushNotification:
        row = PushNotification(
            recipient_scope=str(recipient_scope or "").strip() or "direct_tokens",
            title=str(title or "").strip(),
            body=str(body or "").strip(),
            provider=str(provider or "").strip() or "firebase_fcm",
            channel_id=str(channel_id or "").strip() or "general",
            image_url=str(image_url or "").strip() or None,
            sent_by_admin_id=sent_by_admin_id,
            target_user_ids=target_user_ids or [],
            data_payload=data_payload or {},
            provider_response=provider_response or {},
            status=str(status or "").strip() or "queued",
        )
        self.session.add(row)
        self.session.flush()
        return row

    def finalize_push_notification(
        self,
        *,
        row: PushNotification,
        status: str,
        success_count: int | None = None,
        failure_count: int | None = None,
        invalid_tokens: list[str] | None = None,
        provider_response: dict[str, Any] | None = None,
        error_message: str | None = None,
        sent_at: datetime | None = None,
    ) -> PushNotification:
        row.status = str(status or "").strip() or row.status
        if success_count is not None:
            row.success_count = max(int(success_count), 0)
        if failure_count is not None:
            row.failure_count = max(int(failure_count), 0)
        if invalid_tokens is not None:
            unique_invalid: list[str] = []
            seen: set[str] = set()
            for token in invalid_tokens:
                value = str(token or "").strip()
                if not value or value in seen:
                    continue
                seen.add(value)
                unique_invalid.append(value)
            row.invalid_tokens = unique_invalid
            row.invalid_token_count = len(unique_invalid)
        if provider_response is not None:
            row.provider_response = provider_response
        if error_message is not None:
            row.error_message = error_message
        if sent_at is not None:
            row.sent_at = sent_at
        self.session.flush()
        return row

    def list_push_notifications(self, *, limit: int = 100, offset: int = 0) -> list[PushNotification]:
        effective_limit = max(1, min(limit, 500))
        effective_offset = max(0, offset)
        return self.session.scalars(
            select(PushNotification).order_by(PushNotification.created_at.desc()).offset(effective_offset).limit(effective_limit)
        ).all()

    def ensure_admin_user(
        self,
        *,
        phone: str,
        name: str,
        email: str | None = None,
        password_hash: str | None = None,
        status: str = "active",
        role: str = "admin",
        can_manage_users: bool = False,
        can_manage_orders: bool = False,
        can_manage_pricing: bool = False,
        can_manage_content: bool = False,
        can_send_push: bool = False,
        notes: str | None = None,
        blocked_at: datetime | None = None,
        deleted_at: datetime | None = None,
        last_login_at: datetime | None = None,
        custom_fields: dict[str, Any] | None = None,
    ) -> AdminUser:
        normalized_phone = normalize_phone(phone)
        admin_user = self.session.scalar(select(AdminUser).where(AdminUser.phone.in_(phone_lookup_candidates(phone))))
        if admin_user is None:
            admin_user = AdminUser(phone=normalized_phone, name=name)
            self.session.add(admin_user)
        admin_user.phone = normalized_phone
        admin_user.name = name
        admin_user.email = email
        if password_hash is not None:
            admin_user.password_hash = password_hash
        admin_user.status = status
        admin_user.role = role
        admin_user.can_manage_users = can_manage_users
        admin_user.can_manage_orders = can_manage_orders
        admin_user.can_manage_pricing = can_manage_pricing
        admin_user.can_manage_content = can_manage_content
        admin_user.can_send_push = can_send_push
        admin_user.notes = notes
        admin_user.blocked_at = blocked_at
        admin_user.deleted_at = deleted_at
        admin_user.last_login_at = last_login_at
        admin_user.custom_fields = custom_fields or {}
        self.session.flush()
        return admin_user

    def build_order_number(self) -> str:
        return f"ORD-{utcnow().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"

    def get_active_exchange_rate(
        self,
        *,
        base_currency: str,
        quote_currency: str,
        at_time: datetime | None = None,
    ) -> ExchangeRate | None:
        if base_currency == quote_currency:
            return None
        now = at_time or utcnow()
        return self.session.scalar(
            select(ExchangeRate).where(
                ExchangeRate.base_currency == base_currency,
                ExchangeRate.quote_currency == quote_currency,
                ExchangeRate.active.is_(True),
                ExchangeRate.effective_at <= now,
                or_(ExchangeRate.expires_at.is_(None), ExchangeRate.expires_at > now),
            )
            .order_by(ExchangeRate.effective_at.desc(), ExchangeRate.id.desc())
            .limit(1)
        )

    def _rule_specificity(
        self,
        *,
        rule_scope: str,
        package_code: str | None,
        country_code: str | None,
        provider_code: str | None,
    ) -> int:
        if rule_scope == "package" and package_code:
            return 4
        if rule_scope == "country" and country_code:
            return 3
        if rule_scope == "provider" and provider_code:
            return 2
        if rule_scope == "global":
            return 1
        return 0

    def get_best_pricing_rule(
        self,
        *,
        service_type: str,
        package_code: str | None,
        country_code: str | None,
        provider_code: str | None,
        at_time: datetime | None = None,
    ) -> PricingRule | None:
        now = at_time or utcnow()
        scope_filters = [PricingRule.rule_scope == "global"]
        if package_code:
            scope_filters.append(and_(PricingRule.rule_scope == "package", PricingRule.package_code == package_code))
        if country_code:
            scope_filters.append(and_(PricingRule.rule_scope == "country", PricingRule.country_code == country_code))
        if provider_code:
            scope_filters.append(and_(PricingRule.rule_scope == "provider", PricingRule.provider_code == provider_code))
        specificity = case(
            (PricingRule.rule_scope == "package", 4),
            (PricingRule.rule_scope == "country", 3),
            (PricingRule.rule_scope == "provider", 2),
            else_=1,
        )
        return self.session.scalar(
            select(PricingRule).where(
                PricingRule.service_type == service_type,
                PricingRule.active.is_(True),
                or_(PricingRule.starts_at.is_(None), PricingRule.starts_at <= now),
                or_(PricingRule.ends_at.is_(None), PricingRule.ends_at > now),
                or_(*scope_filters),
            )
            .order_by(
                specificity.desc(),
                PricingRule.priority.desc(),
                PricingRule.created_at.desc(),
                PricingRule.id.desc(),
            )
            .limit(1)
        )

    def get_best_discount_rule(
        self,
        *,
        service_type: str,
        package_code: str | None,
        country_code: str | None,
        provider_code: str | None,
        at_time: datetime | None = None,
    ) -> DiscountRule | None:
        now = at_time or utcnow()
        scope_filters = [DiscountRule.rule_scope == "global"]
        if package_code:
            scope_filters.append(and_(DiscountRule.rule_scope == "package", DiscountRule.package_code == package_code))
        if country_code:
            scope_filters.append(and_(DiscountRule.rule_scope == "country", DiscountRule.country_code == country_code))
        if provider_code:
            scope_filters.append(and_(DiscountRule.rule_scope == "provider", DiscountRule.provider_code == provider_code))
        specificity = case(
            (DiscountRule.rule_scope == "package", 4),
            (DiscountRule.rule_scope == "country", 3),
            (DiscountRule.rule_scope == "provider", 2),
            else_=1,
        )
        return self.session.scalar(
            select(DiscountRule).where(
                DiscountRule.service_type == service_type,
                DiscountRule.active.is_(True),
                or_(DiscountRule.starts_at.is_(None), DiscountRule.starts_at <= now),
                or_(DiscountRule.ends_at.is_(None), DiscountRule.ends_at > now),
                or_(*scope_filters),
            )
            .order_by(
                specificity.desc(),
                DiscountRule.priority.desc(),
                DiscountRule.created_at.desc(),
                DiscountRule.id.desc(),
            )
            .limit(1)
        )

    def _calculate_adjustment_minor(
        self,
        *,
        adjustment_type: str,
        adjustment_value: float,
        basis_minor: int,
    ) -> int:
        if adjustment_type == "fixed":
            return max(int(round(adjustment_value)), 0)
        return max(int(round(basis_minor * (adjustment_value / 100.0))), 0)

    @staticmethod
    def _markup_percent_from_exchange(rate_row: "ExchangeRate | None") -> float:
        # Markup is configured on the active sale-currency exchange-rate row
        # (exchange_rates.custom_fields.markupPercent), the single source of truth
        # the admin panel + public /exchange-rates/current endpoint already use.
        if rate_row is None:
            return 0.0
        custom = rate_row.custom_fields or {}
        parsed = parse_provider_float(custom.get("markupPercent", custom.get("markup_percent")))
        if parsed is None or parsed < 0:
            return 0.0
        return parsed

    def save_managed_order(
        self,
        *,
        user_data: dict[str, Any] | None = None,
        user_id: str | None = None,
        platform_code: str,
        platform_name: str | None,
        order_request: dict[str, Any],
        provider_response: dict[str, Any],
        currency_code: str | None = None,
        provider_currency_code: str | None = None,
        exchange_rate: float | None = None,
        sale_price_minor: int | None = None,
        provider_price_minor: int | None = None,
        country_code: str | None = None,
        country_name: str | None = None,
        package_code: str | None = None,
        package_slug: str | None = None,
        package_name: str | None = None,
        payment_method: str | None = None,
        payment_provider: str | None = None,
        custom_fields: dict[str, Any] | None = None,
        event_actor_type: str = "user",
        event_actor_phone: str | None = None,
        event_source: str = "internal_api",
        auto_commit: bool = True,
    ) -> tuple[CustomerOrder, OrderItem]:
        # Prefer an explicit owner id. ensure_user is a FULL-ROW UPSERT keyed by
        # phone — it reassigns status/is_loyalty/notes/blocked_at/deleted_at/
        # last_login_at from its kwargs, nulling anything the caller's snapshot
        # omits. Booking an order must never rewrite the customer's account, and
        # on the admin-assigned path the caller is not the owner at all, so the
        # phone lookup would attribute the order to the wrong person.
        user = self.session.get(AppUser, user_id) if user_id else None
        if user_id and user is None:
            raise ValueError(f"Unknown order owner {user_id!r}")
        if user is None:
            if not user_data:
                raise ValueError("save_managed_order requires either user_id or user_data")
            user = self.ensure_user(**user_data)
        _ = platform_name
        provider_obj = provider_response.get("obj") or {}
        package_info = (order_request.get("packageInfoList") or [{}])[0]
        txn_id = provider_obj.get("transactionId") or order_request.get("transactionId")
        item = self.session.scalar(
            select(OrderItem).where(OrderItem.provider_transaction_id == txn_id)
        )
        order = item.customer_order if item is not None else None
        if order is None:
            order = CustomerOrder(order_number=self.build_order_number())
            self.session.add(order)
        if item is None:
            item = OrderItem(service_type="esim")
            self.session.add(item)
        now = utcnow()
        source_provider_price_minor = provider_price_minor
        if source_provider_price_minor is None:
            source_provider_price_minor = parse_provider_int(package_info.get("price"))
        if source_provider_price_minor is None:
            source_provider_price_minor = 0
        source_currency_code = provider_currency_code or "USD"
        sale_currency_code = currency_code or source_currency_code
        # Always resolve the active sale-currency exchange-rate row so we can read
        # the configured markup, even when the client supplies its own FX rate.
        rate_row = (
            self.get_active_exchange_rate(
                base_currency=source_currency_code,
                quote_currency=sale_currency_code,
                at_time=now,
            )
            if source_currency_code != sale_currency_code
            else None
        )
        applied_exchange_rate = exchange_rate
        if applied_exchange_rate is None:
            if source_currency_code == sale_currency_code:
                applied_exchange_rate = 1.0
            else:
                if rate_row is None:
                    raise ValueError(
                        f"No active exchange rate for {source_currency_code} -> {sale_currency_code}"
                    )
                applied_exchange_rate = rate_row.rate
        provider_price_major = source_provider_price_minor / ESIM_ACCESS_PRICE_UNIT
        converted_provider_price_minor = int(round(provider_price_major * applied_exchange_rate))
        pricing_rule = self.get_best_pricing_rule(
            service_type="esim",
            package_code=package_code or package_info.get("packageCode"),
            country_code=country_code,
            provider_code="esim_access",
            at_time=now,
        )
        pricing_basis_minor = converted_provider_price_minor
        subtotal_minor = converted_provider_price_minor
        markup_minor = 0
        # An 'absolute' pricing rule sets an EXACT sale price (in sale-currency minor
        # units) chosen by the admin. It replaces provider-cost + markup entirely and
        # is NOT 250-rounded, so the exact price the admin typed is what shows and is
        # charged. (Contrast: 'fixed' ADDS a flat amount to cost; 'percent' scales it.)
        is_absolute_price = pricing_rule is not None and pricing_rule.adjustment_type == "absolute"
        if is_absolute_price:
            total_before_discount_minor = max(int(round(pricing_rule.adjustment_value)), 0)
            markup_minor = max(total_before_discount_minor - subtotal_minor, 0)  # implied delta, for audit only
        else:
            if pricing_rule is not None:
                markup_minor = self._calculate_adjustment_minor(
                    adjustment_type=pricing_rule.adjustment_type,
                    adjustment_value=pricing_rule.adjustment_value,
                    basis_minor=pricing_basis_minor,
                )
            else:
                # No explicit pricing rule: apply the configured exchange-rate markup.
                markup_percent = self._markup_percent_from_exchange(rate_row)
                if markup_percent > 0:
                    markup_minor = self._calculate_adjustment_minor(
                        adjustment_type="percent",
                        adjustment_value=markup_percent,
                        basis_minor=pricing_basis_minor,
                    )
            total_before_discount_minor = subtotal_minor + markup_minor
        discount_rule = self.get_best_discount_rule(
            service_type="esim",
            package_code=package_code or package_info.get("packageCode"),
            country_code=country_code,
            provider_code="esim_access",
            at_time=now,
        )
        discount_basis_minor = subtotal_minor
        if discount_rule is not None and discount_rule.applies_to in {"item_total", "total_price", "booking_total"}:
            discount_basis_minor = total_before_discount_minor
        discount_minor = 0
        if discount_rule is not None:
            discount_minor = self._calculate_adjustment_minor(
                adjustment_type=discount_rule.discount_type,
                adjustment_value=discount_rule.discount_value,
                basis_minor=discount_basis_minor,
            )
        computed_sale_price_minor = max(total_before_discount_minor - discount_minor, 0)
        # Consumer IQD prices are rounded to the nearest 250 dinars — EXCEPT an
        # 'absolute' exact price, which must display/charge exactly as entered.
        if (sale_currency_code or "").upper() == "IQD" and not is_absolute_price:
            computed_sale_price_minor = round_to_step(computed_sale_price_minor, IQD_ROUNDING_STEP)
        # Server-authoritative pricing: the server-computed IQD price is the source of
        # truth so a tampered client cannot underpay. The client-supplied salePriceMinor
        # is recorded for audit and a deviation is logged.
        final_sale_price = computed_sale_price_minor
        if sale_price_minor is not None and sale_price_minor != final_sale_price:
            LOGGER.warning(
                "managed_order.price_deviation client=%s server=%s currency=%s provider_minor=%s rate=%s markup_minor=%s",
                sale_price_minor,
                final_sale_price,
                sale_currency_code,
                source_provider_price_minor,
                applied_exchange_rate,
                markup_minor,
            )
        order.user = user
        order.order_status = "BOOKED" if provider_response.get("success") else "FAILED"
        order.payment_method = str(payment_method or "").strip().lower() or None
        order.payment_provider = str(payment_provider or "").strip().lower() or None
        order.currency_code = sale_currency_code
        order.exchange_rate = applied_exchange_rate
        order.subtotal_minor = subtotal_minor
        order.markup_minor = markup_minor
        order.discount_minor = discount_minor
        order.total_minor = final_sale_price
        order.booked_at = now
        item.customer_order = order
        item.item_status = "BOOKED" if provider_response.get("success") else "FAILED"
        item.provider_order_no = provider_obj.get("orderNo")
        item.provider_transaction_id = provider_obj.get("transactionId") or order_request.get("transactionId")
        item.provider_status = "SUCCESS" if provider_response.get("success") else "FAILED"
        item.payment_method = str(payment_method or "").strip().lower() or None
        item.payment_provider = str(payment_provider or "").strip().lower() or None
        item.country_code = country_code
        item.country_name = country_name
        item.package_code = package_code or package_info.get("packageCode")
        item.package_slug = package_slug
        item.package_name = package_name
        quantity = parse_provider_int(package_info.get("count"))
        item.quantity = quantity if quantity and quantity > 0 else 1
        item.provider_price_minor = converted_provider_price_minor
        item.markup_minor = markup_minor
        item.discount_minor = discount_minor
        item.sale_price_minor = final_sale_price
        item.applied_pricing_rule_id = pricing_rule.id if pricing_rule else None
        item.applied_discount_rule_id = discount_rule.id if discount_rule else None
        item.applied_pricing_rule_type = pricing_rule.adjustment_type if pricing_rule else None
        item.applied_pricing_rule_value = pricing_rule.adjustment_value if pricing_rule else None
        item.applied_pricing_rule_basis = pricing_rule.applies_to if pricing_rule else None
        item.applied_discount_rule_type = discount_rule.discount_type if discount_rule else None
        item.applied_discount_rule_value = discount_rule.discount_value if discount_rule else None
        item.applied_discount_rule_basis = discount_rule.applies_to if discount_rule else None
        item.booked_at = now
        item.last_provider_sync_at = now
        checkout_snapshot = self._build_order_item_checkout_snapshot(
            order_request=order_request,
            provider_response=provider_response,
            order_item=item,
        )
        package_metadata = self._build_order_item_package_metadata(item)
        item.custom_fields = self._merge_json_dict(
            custom_fields or {},
            {
                "checkoutSnapshot": checkout_snapshot,
                "packageMetadata": package_metadata,
                "clientSalePriceMinor": sale_price_minor,
                "serverSalePriceMinor": final_sale_price,
            },
        )
        self.session.flush()
        self.ensure_profile_placeholder_for_order_item(
            order_item=item,
            order_request=order_request,
            provider_response=provider_response,
        )
        self.add_event(
            customer_order=order,
            order_item=item,
            profile=None,
            service_type="esim",
            event_type="BOOKED",
            source=event_source,
            # Who PLACED the order, which is not always who owns it — an
            # admin-assigned order is booked by the admin for the customer.
            actor_type=event_actor_type,
            actor_phone=event_actor_phone or user.phone,
            platform_code=platform_code,
            status_before=None,
            status_after="BOOKED",
            note="Managed order created",
            payload={
                "orderRequest": order_request,
                "providerResponse": provider_response,
                "pricingSnapshot": {
                    "providerPriceMinor": converted_provider_price_minor,
                    "currencyCode": sale_currency_code,
                    "exchangeRate": applied_exchange_rate,
                    "markupMinor": markup_minor,
                    "discountMinor": discount_minor,
                    "salePriceMinor": final_sale_price,
                    "clientSalePriceMinor": sale_price_minor,
                    "pricingRuleId": pricing_rule.id if pricing_rule else None,
                    "discountRuleId": discount_rule.id if discount_rule else None,
                },
            },
        )
        if auto_commit:
            try:
                self.session.commit()
            except IntegrityError:
                # A concurrent call inserted the same provider_transaction_id first
                # and the unique constraint (uq_order_items_provider_transaction_id)
                # rejected our duplicate. No data is corrupted — recover idempotently
                # by returning the row the winning transaction committed.
                self.session.rollback()
                existing = (
                    self.session.scalar(
                        select(OrderItem).where(OrderItem.provider_transaction_id == txn_id)
                    )
                    if txn_id
                    else None
                )
                if existing is None:
                    raise
                return existing.customer_order, existing
            self.session.refresh(order)
            self.session.refresh(item)
        else:
            self.session.flush()
        return order, item

    def ensure_profile_placeholder_for_order_item(
        self,
        *,
        order_item: OrderItem,
        order_request: dict[str, Any] | None = None,
        provider_response: dict[str, Any] | None = None,
    ) -> ESimProfile:
        profile = self.session.scalar(select(ESimProfile).where(ESimProfile.order_item_id == order_item.id))
        if profile is None:
            profile = ESimProfile(order_item=order_item)
            self.session.add(profile)
        customer_order = order_item.customer_order
        profile.user = customer_order.user if customer_order is not None else None
        profile.user_id = customer_order.user_id if customer_order is not None else profile.user_id
        profile.app_status = profile.app_status or order_item.item_status or "BOOKED"
        profile.provider_status = profile.provider_status or order_item.provider_status
        profile.installed = bool(profile.installed)
        if profile.validity_days is None:
            profile.validity_days = self._resolve_validity_days(
                profile_custom_fields=profile.custom_fields,
                order_item_custom_fields=order_item.custom_fields,
                order_request=order_request,
            )

        provider_obj = (provider_response or {}).get("obj") or {}
        profile.activation_code = profile.activation_code or provider_obj.get("ac")
        profile.qr_code_url = profile.qr_code_url or provider_obj.get("qrCodeUrl")
        profile.install_url = profile.install_url or provider_obj.get("shortUrl") or provider_obj.get("installUrl")
        profile.last_provider_sync_at = profile.last_provider_sync_at or utcnow()
        profile.custom_fields = self._merge_json_dict(
            profile.custom_fields,
            self._merge_json_dict(
                order_item.custom_fields or {},
                {
                    "activationCode": profile.activation_code,
                    "qrCodeUrl": profile.qr_code_url,
                    "installUrl": profile.install_url,
                },
            ),
        )
        self.session.flush()
        return profile

    @staticmethod
    def _stored_provider_esim_status(profile: ESimProfile) -> str | None:
        custom_fields = profile.custom_fields if isinstance(profile.custom_fields, dict) else {}
        value = custom_fields.get("providerEsimStatus") or custom_fields.get("provider_esim_status")
        return str(value) if value is not None else None

    @staticmethod
    def _provider_install_evidence(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {}
        fields = {
            "downloadTime": (
                payload.get("downloadTime")
                or payload.get("download_time")
                or payload.get("downloadedTime")
                or payload.get("installationTime")
                or payload.get("installation_time")
            ),
            "eid": payload.get("eid") or payload.get("EID"),
            "deviceType": payload.get("deviceType") or payload.get("device_type"),
            "deviceBrand": payload.get("deviceBrand") or payload.get("device_brand"),
            "deviceModel": payload.get("deviceModel") or payload.get("device_model"),
        }
        return {key: value for key, value in fields.items() if value not in (None, "")}

    @staticmethod
    def _provider_downloaded_at(payload: dict[str, Any]) -> datetime | None:
        evidence = SupabaseStore._provider_install_evidence(payload)
        value = evidence.get("downloadTime")
        return parse_provider_datetime(str(value)) if value is not None else None

    def _apply_provider_install_evidence(self, profile: ESimProfile, payload: dict[str, Any]) -> bool:
        evidence = self._provider_install_evidence(payload)
        if not evidence:
            return False
        if not profile.installed:
            profile.installed = True
            profile.installed_at = self._provider_downloaded_at(payload) or utcnow()
            return True
        if profile.installed_at is None:
            profile.installed_at = self._provider_downloaded_at(payload) or utcnow()
            return True
        return False

    @staticmethod
    def _stored_provider_install_evidence(profile: ESimProfile) -> dict[str, Any]:
        custom_fields = profile.custom_fields if isinstance(profile.custom_fields, dict) else {}
        value = custom_fields.get("providerInstallEvidence") or custom_fields.get("provider_install_evidence")
        return value if isinstance(value, dict) else {}

    def _resolve_profile_app_status(
        self,
        profile: ESimProfile,
        *,
        provider_esim_status: str | None = None,
        provider_smdp_status: str | None = None,
        fallback_status: str | None = None,
        used_data_mb: int | float | None = None,
        provider_install_confirmed: bool = False,
    ) -> str | None:
        normalized_esim = normalize_esim_status(provider_esim_status)
        normalized_smdp = normalize_esim_status(provider_smdp_status)
        normalized_fallback = normalize_esim_status(fallback_status)

        # Terminal lifecycle is determined ONLY by `esimStatus` (the actual eSIM
        # lifecycle) and a known-good `fallback_status`. **`smdpStatus` MUST NOT
        # drive terminal status.** smdpStatus tracks the SM-DP+ provisioning
        # slot — `RELEASED` means "pending download", `INSTALLATION` means
        # "downloading", and `DELETED` means "the device has downloaded the
        # profile and the SM-DP+ slot has been freed". `DELETED` is the *normal
        # healthy post-install state*. We previously had a bug where
        # smdpStatus=DELETED leaked into the terminal check and incorrectly
        # marked working eSIMs as CANCELLED (one such profile: iccid ...6331).
        if _is_terminal_esim_status(normalized_esim):
            return normalized_esim
        # Only honor a terminal fallback when the fresh provider response
        # didn't give us a non-terminal esimStatus to override it. This is the
        # recovery path for rows previously stuck on the old smdpStatus bug —
        # the next sync sees esimStatus=GOT_RESOURCE/ONBOARDING/IN_USE and
        # discards the stale CANCELLED fallback.
        if not normalized_esim and _is_terminal_esim_status(normalized_fallback):
            return normalized_fallback

        # Once a profile has been confirmed installed AND activated (either by
        # the app's INSTALL action or by provider download evidence), treat
        # any non-terminal provider state as ACTIVE. The provider can lag
        # 30-90 s before reporting IN_USE after first connection, and
        # bouncing the user back to PROVIDER_WAITING for a working eSIM was
        # confusing them.
        if profile.installed and profile.activated_at is not None:
            return "ACTIVE"

        provider_active = _has_provider_active_signal(
            provider_esim_status,
            provider_smdp_status,
            fallback_status,
        )
        if used_data_mb is not None:
            try:
                provider_active = provider_active or float(used_data_mb) > 0
            except (TypeError, ValueError):
                pass

        if provider_active:
            return "ACTIVE" if bool(profile.installed) else PROVIDER_WAITING_STATUS

        if bool(profile.installed) and provider_install_confirmed:
            return "ACTIVE"

        if (
            bool(profile.installed)
            or _has_provider_install_signal(provider_esim_status, provider_smdp_status, fallback_status)
            or normalized_fallback == PROVIDER_WAITING_STATUS
        ):
            return PROVIDER_WAITING_STATUS

        for normalized in (normalized_esim, normalized_fallback, normalized_smdp):
            if normalized:
                return normalized
        return fallback_status

    def _apply_terminal_side_effects(
        self,
        profile: ESimProfile,
        *,
        source: str,
    ) -> bool:
        """When app_status normalizes to a terminal state, stamp the matching
        timestamp column so admin/audit queries can rely on canceled_at /
        refunded_at / revoked_at instead of grepping app_status strings.

        Production rows currently show ``CANCELLED`` profiles with
        ``canceled_at = NULL`` because the previous webhook/sync path only
        updated app_status, not the lifecycle timestamps. This back-fills the
        timestamp on every sync, idempotent.
        """
        status = (profile.app_status or "").upper()
        if status not in _TERMINAL_ESIM_STATUSES:
            return False
        now = utcnow()
        changed = False
        order_item = profile.order_item
        customer_order = order_item.customer_order if order_item is not None else None
        if status == "CANCELLED" and profile.canceled_at is None:
            profile.canceled_at = now
            if order_item is not None and order_item.canceled_at is None:
                order_item.canceled_at = now
            changed = True
        elif status == "REVOKED" and profile.revoked_at is None:
            profile.revoked_at = now
            if order_item is not None and order_item.revoked_at is None:
                order_item.revoked_at = now
            changed = True
        elif status == "REFUNDED" and profile.refunded_at is None:
            profile.refunded_at = now
            if order_item is not None and order_item.refunded_at is None:
                order_item.refunded_at = now
            changed = True
        # Mirror status on order_item / customer_order so admin tooling sees
        # the same lifecycle in one query.
        if order_item is not None:
            order_item.item_status = status
        if customer_order is not None:
            customer_order.order_status = status
        return changed

    def _apply_active_side_effects(
        self,
        profile: ESimProfile,
        *,
        source: str,
        actor_phone: str | None = None,
        platform_code: str | None = None,
    ) -> bool:
        """Fill activation fields only after install + provider-active agree.

        Called from sync_profiles, sync_usage_records, and record_webhook
        right after `profile.app_status` is assigned. Returns True when
        side-effects were actually applied (i.e. a state transition happened),
        so the caller can decide whether to emit an extra lifecycle event.

        Idempotent: safe to call multiple times — only fills in fields that
        are still None.
        """
        if (profile.app_status or "").upper() != "ACTIVE":
            return False
        if not profile.installed:
            profile.app_status = PROVIDER_WAITING_STATUS
            return False
        # If everything is already in the activated shape, nothing to do.
        already_active = (
            profile.installed
            and profile.activated_at is not None
            and (
                profile.expires_at is not None
                or not profile.validity_days
            )
        )
        if already_active:
            return False
        now = utcnow()
        if profile.installed_at is None:
            profile.installed_at = now
        if profile.activated_at is None:
            profile.activated_at = profile.installed_at or now
        if profile.validity_days and profile.expires_at is None:
            profile.expires_at = profile.activated_at + timedelta(days=profile.validity_days)
        order_item = profile.order_item
        if order_item is not None:
            order_item.item_status = "ACTIVE"
            if order_item.customer_order is not None:
                order_item.customer_order.order_status = "ACTIVE"
        self.add_event(
            customer_order=order_item.customer_order if order_item is not None else None,
            order_item=order_item,
            profile=profile,
            service_type="esim",
            event_type="PROVIDER_ACTIVATED_AFTER_INSTALL",
            source=source,
            actor_type="system",
            actor_phone=actor_phone,
            platform_code=platform_code,
            status_before=None,
            status_after="ACTIVE",
            note="Provider confirmed active service after install.",
            payload={},
        )
        return True

    def sync_profiles(
        self,
        provider_response: dict[str, Any],
        *,
        platform_code: str | None = None,
        platform_name: str | None = None,
        actor_phone: str | None = None,
    ) -> list[ESimProfile]:
        result: list[ESimProfile] = []
        for item in ((provider_response.get("obj") or {}).get("esimList") or []):
            # The eSIM Access account is shared with Wings (Laveen's agency platform), whose
            # orders carry transactionIds starting "WINGS-". Those eSIMs belong to Wings: never
            # import one here as a Tulip order or profile.
            if str(item.get("transactionId") or "").upper().startswith(WINGS_TRANSACTION_PREFIX):
                continue
            order_item = None
            if item.get("orderNo"):
                order_item = self.session.scalar(select(OrderItem).where(OrderItem.provider_order_no == item["orderNo"]))
            if order_item is None:
                customer_order = CustomerOrder(
                    order_number=self.build_order_number(),
                    order_status=item.get("esimStatus") or "PENDING",
                    booked_at=utcnow(),
                )
                self.session.add(customer_order)
                self.session.flush()
                order_item = OrderItem(
                    customer_order=customer_order,
                    service_type="esim",
                    item_status=item.get("esimStatus") or "PENDING",
                    provider="esim_access",
                    provider_order_no=item.get("orderNo"),
                    provider_transaction_id=item.get("transactionId"),
                    provider_status=item.get("smdpStatus"),
                    booked_at=utcnow(),
                )
                self.session.add(order_item)
                self.session.flush()
            profile = None
            if item.get("iccid"):
                profile = self.session.scalar(select(ESimProfile).where(ESimProfile.iccid == item["iccid"]))
            if profile is None and item.get("esimTranNo"):
                profile = self.session.scalar(select(ESimProfile).where(ESimProfile.esim_tran_no == item["esimTranNo"]))
            if profile is None and order_item is not None:
                # Reuse the order's placeholder row (created at purchase time) instead of
                # inserting a second profile, which previously produced duplicate cards.
                profile = self.session.scalar(
                    select(ESimProfile)
                    .where(
                        ESimProfile.order_item_id == order_item.id,
                        ESimProfile.iccid.is_(None),
                        ESimProfile.esim_tran_no.is_(None),
                    )
                    .order_by(ESimProfile.id.asc())
                    .limit(1)
                )
            if profile is None:
                profile = ESimProfile()
                self.session.add(profile)
            before = profile.app_status
            raw_total, total_unit = _pick_first_provider_int_with_unit(
                item,
                (
                    "totalDataMb",
                    "totalVolume",
                    "totalData",
                    "totalDataKb",
                    "totalDataBytes",
                ),
            )
            raw_used, used_unit = _pick_first_provider_int_with_unit(
                item,
                (
                    "usedDataMb",
                    "orderUsage",
                    "dataUsage",
                    "usedDataKb",
                    "usedDataBytes",
                    "dataUsageBytes",
                ),
            )
            total_data_mb, used_data_mb, _detected_unit = normalize_usage_pair_to_mb(
                total_raw=raw_total,
                used_raw=raw_used,
                unit_hint=(
                    total_unit
                    or used_unit
                    or str(
                        item.get("usageUnit")
                        or item.get("dataUnit")
                        or item.get("volumeUnit")
                        or item.get("unit")
                        or ""
                    )
                ),
            )
            remaining_data_mb = None
            if total_data_mb is not None and used_data_mb is not None:
                remaining_data_mb = max(total_data_mb - used_data_mb, 0)
            validity_days = parse_provider_int(item.get("totalDuration"))
            status_after = item.get("esimStatus")
            expires_at = parse_provider_datetime(item.get("expiredTime"))
            profile.order_item = order_item
            profile.user = order_item.customer_order.user
            profile.esim_tran_no = item.get("esimTranNo")
            profile.iccid = item.get("iccid")
            profile.activation_code = item.get("ac")
            profile.qr_code_url = item.get("qrCodeUrl")
            profile.install_url = item.get("shortUrl")
            profile.provider_status = item.get("smdpStatus")
            install_evidence = self._provider_install_evidence(item)
            self._apply_provider_install_evidence(profile, item)
            profile.app_status = self._resolve_profile_app_status(
                profile,
                provider_esim_status=status_after,
                provider_smdp_status=profile.provider_status,
                fallback_status=profile.app_status,
                used_data_mb=used_data_mb,
                provider_install_confirmed=bool(install_evidence),
            )
            profile.data_type = None if item.get("dataType") is None else str(item.get("dataType"))
            profile.total_data_mb = total_data_mb
            profile.used_data_mb = used_data_mb
            profile.remaining_data_mb = remaining_data_mb
            profile.validity_days = validity_days or self._resolve_validity_days(
                profile_custom_fields=profile.custom_fields,
                order_item_custom_fields=order_item.custom_fields,
            )
            if expires_at is not None:
                profile.expires_at = expires_at
            elif profile.activated_at is not None and validity_days and profile.expires_at is None:
                profile.expires_at = profile.activated_at + timedelta(days=validity_days)
            profile.last_provider_sync_at = utcnow()
            support_topup_type = self._resolve_support_topup_type(
                profile_custom_fields=profile.custom_fields,
                order_item_custom_fields=order_item.custom_fields,
            )
            profile.custom_fields = self._merge_json_dict(
                profile.custom_fields,
                {
                    "usageUnit": "MB",
                    "packageDataMb": total_data_mb,
                    "supportTopUpType": support_topup_type,
                    "packageMetadata": self._build_order_item_package_metadata(order_item),
                    "checkoutSnapshot": (order_item.custom_fields or {}).get("checkoutSnapshot"),
                    "providerEsimStatus": status_after,
                    "providerSmdpStatus": profile.provider_status,
                    "providerInstallEvidence": install_evidence,
                    "activationCode": profile.activation_code,
                    "qrCodeUrl": profile.qr_code_url,
                    "installUrl": profile.install_url,
                },
            )
            order_item.item_status = profile.app_status or order_item.item_status
            order_item.provider_status = profile.provider_status
            order_item.last_provider_sync_at = utcnow()
            order_item.customer_order.order_status = order_item.item_status or order_item.customer_order.order_status
            # When the provider tells us the profile is terminal (CANCELLED /
            # REVOKED / REFUNDED / EXPIRED), set the matching timestamp so
            # admin reports and audit SQL don't see "CANCELLED but canceled_at
            # IS NULL" drift. We've seen plenty of those rows in production.
            self._apply_terminal_side_effects(profile, source="provider_sync")
            self.add_event(
                customer_order=order_item.customer_order,
                order_item=order_item,
                profile=profile,
                service_type="esim",
                event_type="PROVIDER_SYNC",
                source="provider_query",
                actor_type="system",
                actor_phone=actor_phone,
                platform_code=platform_code,
                status_before=before,
                status_after=profile.app_status,
                note="Profile synced from provider query",
                payload=item,
            )
            # Provider-active signals only become app-active after the app has
            # confirmed install. Provider install/download evidence also
            # starts the app lifecycle immediately.
            self._apply_active_side_effects(
                profile,
                source="provider_sync",
                actor_phone=actor_phone,
                platform_code=platform_code,
            )
            result.append(profile)
        self.session.commit()
        return result

    def sync_usage_records(
        self,
        provider_response: dict[str, Any],
        *,
        actor_phone: str | None = None,
    ) -> list[ESimProfile]:
        result: list[ESimProfile] = []
        usage_records = ((provider_response.get("obj") or {}).get("esimUsageList") or [])
        for record in usage_records:
            esim_tran_no = record.get("esimTranNo")
            if not esim_tran_no:
                continue
            profile = self.session.scalar(select(ESimProfile).where(ESimProfile.esim_tran_no == esim_tran_no))
            if profile is None:
                continue
            before = profile.used_data_mb
            raw_total, total_unit = _pick_first_provider_int_with_unit(
                record,
                (
                    "totalDataMb",
                    "totalData",
                    "totalDataKb",
                    "totalDataBytes",
                ),
            )
            raw_used, used_unit = _pick_first_provider_int_with_unit(
                record,
                (
                    "usedDataMb",
                    "dataUsage",
                    "usedDataKb",
                    "usedDataBytes",
                    "dataUsageBytes",
                ),
            )
            total_data_mb, used_data_mb, _detected_unit = normalize_usage_pair_to_mb(
                total_raw=raw_total,
                used_raw=raw_used,
                unit_hint=(
                    total_unit
                    or used_unit
                    or str(
                        record.get("usageUnit")
                        or record.get("dataUnit")
                        or record.get("volumeUnit")
                        or record.get("unit")
                        or ""
                    )
                ),
            )
            remaining_data_mb = None
            if total_data_mb is not None and used_data_mb is not None:
                remaining_data_mb = max(total_data_mb - used_data_mb, 0)
            profile.total_data_mb = total_data_mb if total_data_mb is not None else profile.total_data_mb
            profile.used_data_mb = used_data_mb
            profile.remaining_data_mb = remaining_data_mb
            profile.custom_fields = self._merge_json_dict(
                profile.custom_fields,
                {
                    "usageUnit": "MB",
                    "packageDataMb": profile.total_data_mb,
                },
            )
            profile.last_provider_sync_at = parse_provider_datetime(record.get("lastUpdateTime")) or utcnow()
            profile.app_status = self._resolve_profile_app_status(
                profile,
                provider_esim_status=self._stored_provider_esim_status(profile),
                provider_smdp_status=profile.provider_status,
                fallback_status=profile.app_status,
                used_data_mb=used_data_mb,
            )
            self._apply_active_side_effects(
                profile,
                source="provider_usage_sync",
                actor_phone=actor_phone,
                platform_code=None,
            )
            order_item = profile.order_item
            customer_order = order_item.customer_order if order_item is not None else None
            if order_item is not None and profile.app_status:
                order_item.item_status = profile.app_status
                order_item.last_provider_sync_at = profile.last_provider_sync_at
            if customer_order is not None and order_item is not None and order_item.item_status:
                customer_order.order_status = order_item.item_status
            self.add_event(
                customer_order=customer_order,
                order_item=order_item,
                profile=profile,
                service_type="esim",
                event_type="PROVIDER_USAGE_SYNC",
                source="provider_usage_query",
                actor_type="system",
                actor_phone=actor_phone,
                platform_code=None,
                status_before=None if before is None else str(before),
                status_after=None if used_data_mb is None else str(used_data_mb),
                note="Profile usage synced from provider usage query",
                payload=record,
            )
            result.append(profile)
        self.session.commit()
        return result

    def apply_profile_action(
        self,
        *,
        action: str,
        identifier_key: str,
        identifier_value: str,
        platform_code: str | None = None,
        actor_phone: str | None = None,
        note: str | None = None,
        payload: dict[str, Any] | None = None,
        refund_amount_minor: int | None = None,
    ) -> ESimProfile | None:
        if identifier_key == "iccid":
            profile = self.session.scalar(select(ESimProfile).where(ESimProfile.iccid == identifier_value))
        elif identifier_key == "provider_order_no":
            profile = self.session.scalar(
                select(ESimProfile)
                .join(OrderItem, ESimProfile.order_item_id == OrderItem.id)
                .where(OrderItem.provider_order_no == identifier_value)
                .order_by(ESimProfile.updated_at.desc(), ESimProfile.id.desc())
                .limit(1)
            )
        elif identifier_key == "id":
            profile_id = parse_provider_int(identifier_value)
            if profile_id is None:
                self.session.commit()
                return None
            profile = self.session.scalar(select(ESimProfile).where(ESimProfile.id == profile_id))
        else:
            profile = self.session.scalar(select(ESimProfile).where(ESimProfile.esim_tran_no == identifier_value))
        if profile is None:
            self.session.commit()
            return None
        order_item = profile.order_item
        customer_order = order_item.customer_order if order_item is not None else None
        before = profile.app_status
        now = utcnow()
        if action == "install":
            profile.installed = True
            profile.installed_at = profile.installed_at or now
            profile.app_status = self._resolve_profile_app_status(
                profile,
                provider_esim_status=self._stored_provider_esim_status(profile),
                provider_smdp_status=profile.provider_status,
                fallback_status=profile.app_status,
                provider_install_confirmed=bool(self._stored_provider_install_evidence(profile)),
            ) or PROVIDER_WAITING_STATUS
            self._apply_active_side_effects(
                profile,
                source="profile_action_install",
                actor_phone=actor_phone,
                platform_code=platform_code,
            )
            if order_item:
                order_item.item_status = profile.app_status or order_item.item_status
            if customer_order and order_item:
                customer_order.order_status = order_item.item_status or customer_order.order_status
        elif action == "activate":
            profile.installed = True
            profile.installed_at = profile.installed_at or now
            profile.app_status = self._resolve_profile_app_status(
                profile,
                provider_esim_status=self._stored_provider_esim_status(profile),
                provider_smdp_status=profile.provider_status,
                fallback_status=profile.app_status,
                provider_install_confirmed=bool(self._stored_provider_install_evidence(profile)),
            ) or PROVIDER_WAITING_STATUS
            self._apply_active_side_effects(
                profile,
                source="profile_action_activate",
                actor_phone=actor_phone,
                platform_code=platform_code,
            )
            if order_item:
                order_item.item_status = profile.app_status or order_item.item_status
            if customer_order and order_item:
                customer_order.order_status = order_item.item_status or customer_order.order_status
        elif action == "cancel":
            profile.app_status = "CANCELLED"
            profile.canceled_at = now
            if order_item:
                order_item.item_status = "CANCELLED"
                order_item.canceled_at = now
            if customer_order:
                customer_order.order_status = "CANCELLED"
        elif action == "revoke":
            profile.app_status = "REVOKED"
            profile.revoked_at = now
            if order_item:
                order_item.item_status = "REVOKED"
                order_item.revoked_at = now
            if customer_order:
                customer_order.order_status = "REVOKED"
        elif action == "suspend":
            profile.app_status = "SUSPENDED"
            profile.suspended_at = now
            if order_item:
                order_item.item_status = "SUSPENDED"
            if customer_order:
                customer_order.order_status = "SUSPENDED"
        elif action == "unsuspend":
            profile.app_status = self._resolve_profile_app_status(
                profile,
                provider_esim_status=self._stored_provider_esim_status(profile),
                provider_smdp_status=profile.provider_status,
                fallback_status="ACTIVE",
                provider_install_confirmed=bool(self._stored_provider_install_evidence(profile)),
            ) or PROVIDER_WAITING_STATUS
            self._apply_active_side_effects(
                profile,
                source="profile_action_unsuspend",
                actor_phone=actor_phone,
                platform_code=platform_code,
            )
            profile.unsuspended_at = now
            if order_item:
                order_item.item_status = profile.app_status or order_item.item_status
            if customer_order and order_item:
                customer_order.order_status = order_item.item_status or customer_order.order_status
        elif action == "refund":
            profile.app_status = "REFUNDED"
            profile.refunded_at = now
            if order_item:
                order_item.item_status = "REFUNDED"
                order_item.refunded_at = now
                order_item.refund_amount_minor = refund_amount_minor
            if customer_order:
                customer_order.order_status = "REFUNDED"
                customer_order.refunded_minor = refund_amount_minor
        self.add_event(
            customer_order=customer_order,
            order_item=order_item,
            profile=profile,
            service_type="esim",
            event_type=action.upper(),
            source="internal_api",
            actor_type="user",
            actor_phone=actor_phone,
            platform_code=platform_code,
            status_before=before,
            status_after=profile.app_status,
            note=note,
            payload=payload or {},
        )
        self.session.commit()
        self.session.refresh(profile)
        return profile

    def record_webhook(self, payload: dict[str, Any]) -> ESimLifecycleEvent:
        # Idempotency: eSIM Access retries webhook deliveries, and each carries a
        # stable ``notifyId``. If we've already recorded that event, return the
        # original lifecycle row WITHOUT re-applying status/side-effects — a replay
        # must not double-transition a profile (mirrors the FIB webhook dedup in
        # fib_payment_api.py). The lookup is on the stored payload's notifyId; if
        # this audit table grows large, add a functional index on
        # ((payload->>'notifyId')) where source = 'provider_webhook'.
        notify_id = payload.get("notifyId")
        if notify_id:
            existing_event = self.session.scalar(
                select(ESimLifecycleEvent)
                .where(ESimLifecycleEvent.source == "provider_webhook")
                .where(ESimLifecycleEvent.payload["notifyId"].as_string() == str(notify_id))
                .order_by(ESimLifecycleEvent.id.asc())
                .limit(1)
            )
            if existing_event is not None:
                return existing_event
        content = payload.get("content") or {}
        profile = None
        order_item = None
        if content.get("iccid"):
            profile = self.session.scalar(select(ESimProfile).where(ESimProfile.iccid == content["iccid"]))
        if profile is None and content.get("esimTranNo"):
            profile = self.session.scalar(select(ESimProfile).where(ESimProfile.esim_tran_no == content["esimTranNo"]))
        if content.get("orderNo"):
            order_item = self.session.scalar(select(OrderItem).where(OrderItem.provider_order_no == content["orderNo"]))
        if order_item is None and profile is not None:
            order_item = profile.order_item
        customer_order = order_item.customer_order if order_item is not None else None
        normalized_status = (
            normalize_esim_status(content.get("esimStatus")) if content.get("esimStatus") else None
        )
        if profile is not None and (content.get("esimStatus") or content.get("smdpStatus")):
            profile.provider_status = content.get("smdpStatus") or profile.provider_status
            install_evidence = self._provider_install_evidence(content)
            self._apply_provider_install_evidence(profile, content)
            profile.app_status = self._resolve_profile_app_status(
                profile,
                provider_esim_status=content.get("esimStatus"),
                provider_smdp_status=profile.provider_status,
                fallback_status=profile.app_status,
                provider_install_confirmed=bool(install_evidence),
            )
            profile.custom_fields = self._merge_json_dict(
                profile.custom_fields,
                {
                    "providerEsimStatus": content.get("esimStatus"),
                    "providerSmdpStatus": profile.provider_status,
                    "providerInstallEvidence": install_evidence,
                },
            )
            profile.expires_at = parse_provider_datetime(content.get("expiredTime")) or profile.expires_at
            profile.last_provider_sync_at = utcnow()
            self._apply_active_side_effects(
                profile,
                source="provider_webhook",
                actor_phone=None,
                platform_code="provider_webhook",
            )
            # When the webhook reports CANCELLED/REVOKED/REFUNDED, propagate
            # the matching *_at timestamp + cascade to order_item/customer_order.
            self._apply_terminal_side_effects(profile, source="provider_webhook")
        # Use the resolved profile status for item/order tracking. Provider
        # ACTIVE/IN_USE webhooks stay PROVIDER_WAITING until install is known.
        order_status_raw = (
            profile.app_status
            if profile is not None and content.get("esimStatus")
            else normalized_status or normalize_esim_status(content.get("orderStatus")) or content.get("orderStatus")
        )
        if order_item is not None and (content.get("esimStatus") or content.get("orderStatus")):
            order_item.item_status = order_status_raw or order_item.item_status
            order_item.provider_status = content.get("smdpStatus")
            order_item.last_provider_sync_at = utcnow()
        if customer_order is not None and (content.get("esimStatus") or content.get("orderStatus")):
            customer_order.order_status = order_status_raw or customer_order.order_status
        event = self.add_event(
            customer_order=customer_order,
            order_item=order_item,
            profile=profile,
            service_type="esim",
            event_type=payload.get("notifyType", "WEBHOOK"),
            source="provider_webhook",
            actor_type="provider",
            actor_phone=None,
            platform_code="provider_webhook",
            status_before=None,
            status_after=content.get("esimStatus") or content.get("orderStatus"),
            note="Webhook received from eSIM Access",
            payload=payload,
        )
        self.session.commit()
        self.session.refresh(event)
        return event

    def save_pricing_rule(self, payload: dict[str, Any]) -> PricingRule:
        payload = dict(payload)
        if payload.get("active", True) is False:
            ended_at = self._to_app_timezone(payload.get("starts_at")) or utcnow()
            updated_rows = self._deactivate_matching_rows_without_insert(
                model=PricingRule,
                flag_field="active",
                key_fields=[
                    "service_type",
                    "rule_scope",
                    "country_code",
                    "package_code",
                    "provider_code",
                    "applies_to",
                    "currency_code",
                ],
                payload=payload,
                end_field="ends_at",
                end_at=ended_at,
            )
            if updated_rows:
                self.session.commit()
                self.session.refresh(updated_rows[0])
                return updated_rows[0]
        if payload.get("active", True) and payload.get("starts_at") is None:
            payload["starts_at"] = utcnow()
        row = PricingRule(**payload)
        self.session.add(row)
        self.session.flush()
        self._deactivate_previous_flagged_rows(
            model=PricingRule,
            row=row,
            flag_field="active",
            key_fields=[
                "service_type",
                "rule_scope",
                "country_code",
                "package_code",
                "provider_code",
                "applies_to",
                "currency_code",
            ],
            new_start_field="starts_at",
            previous_end_field="ends_at",
        )
        self.session.commit()
        self.session.refresh(row)
        return row

    def save_discount_rule(self, payload: dict[str, Any]) -> DiscountRule:
        payload = dict(payload)
        if payload.get("active", True) is False:
            ended_at = self._to_app_timezone(payload.get("starts_at")) or utcnow()
            updated_rows = self._deactivate_matching_rows_without_insert(
                model=DiscountRule,
                flag_field="active",
                key_fields=[
                    "service_type",
                    "rule_scope",
                    "country_code",
                    "package_code",
                    "provider_code",
                    "applies_to",
                    "currency_code",
                ],
                payload=payload,
                end_field="ends_at",
                end_at=ended_at,
            )
            if updated_rows:
                self.session.commit()
                self.session.refresh(updated_rows[0])
                return updated_rows[0]
        if payload.get("active", True) and payload.get("starts_at") is None:
            payload["starts_at"] = utcnow()
        row = DiscountRule(**payload)
        self.session.add(row)
        self.session.flush()
        self._deactivate_previous_flagged_rows(
            model=DiscountRule,
            row=row,
            flag_field="active",
            key_fields=[
                "service_type",
                "rule_scope",
                "country_code",
                "package_code",
                "provider_code",
                "applies_to",
                "currency_code",
            ],
            new_start_field="starts_at",
            previous_end_field="ends_at",
        )
        self.session.commit()
        self.session.refresh(row)
        return row

    def save_featured_location(self, payload: dict[str, Any]) -> FeaturedLocation:
        # Upsert in place by (service_type, location_type, code) so editing a featured
        # location updates the existing row instead of appending a new row and disabling
        # the old one (which previously grew the table without bound).
        payload = dict(payload)
        service_type = payload.get("service_type") or "esim"
        location_type = payload.get("location_type") or "country"
        code = payload.get("code")
        if payload.get("enabled", True) and payload.get("starts_at") is None:
            payload["starts_at"] = utcnow()
        row = None
        if code is not None:
            row = self.session.scalar(
                select(FeaturedLocation)
                .where(
                    FeaturedLocation.service_type == service_type,
                    FeaturedLocation.location_type == location_type,
                    FeaturedLocation.code == code,
                )
                .order_by(FeaturedLocation.id.desc())
                .limit(1)
            )
        if row is None:
            row = FeaturedLocation(**payload)
            self.session.add(row)
        else:
            for key, value in payload.items():
                setattr(row, key, value)
        self.session.flush()
        self.session.commit()
        self.session.refresh(row)
        return row

    def delete_featured_location(self, featured_location_id: int) -> bool:
        row = self.session.get(FeaturedLocation, featured_location_id)
        if row is None:
            return False
        self.session.delete(row)
        self.session.commit()
        return True

    def save_exchange_rate(self, payload: dict[str, Any]) -> ExchangeRate:
        payload = dict(payload)
        if payload.get("active", True) is False:
            ended_at = self._to_app_timezone(payload.get("effective_at")) or utcnow()
            updated_rows = self._deactivate_matching_rows_without_insert(
                model=ExchangeRate,
                flag_field="active",
                key_fields=["base_currency", "quote_currency"],
                payload=payload,
                end_field="expires_at",
                end_at=ended_at,
            )
            if updated_rows:
                self.session.commit()
                self.session.refresh(updated_rows[0])
                return updated_rows[0]
        if payload.get("effective_at") is None:
            payload["effective_at"] = utcnow()
        row = ExchangeRate(**payload)
        self.session.add(row)
        self.session.flush()
        self._deactivate_previous_flagged_rows(
            model=ExchangeRate,
            row=row,
            flag_field="active",
            key_fields=["base_currency", "quote_currency"],
            new_start_field="effective_at",
            previous_end_field="expires_at",
        )
        self.session.commit()
        self.session.refresh(row)
        return row

    def list_rows(
        self,
        model: Any,
        *,
        exclude: set[str] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        effective_limit = max(1, min(limit, 500))
        effective_offset = max(0, offset)
        rows = self.session.scalars(
            select(model)
            .order_by(model.created_at.desc())
            .offset(effective_offset)
            .limit(effective_limit)
        ).all()
        exclude = exclude or set()
        result = []
        for row in rows:
            result.append(
                {
                    column.name: (
                        self._to_app_timezone(getattr(row, column.name))
                        if isinstance(getattr(row, column.name), datetime)
                        else getattr(row, column.name)
                    )
                    for column in row.__table__.columns
                    if column.name not in exclude
                }
            )
        return result

    def list_public_featured_locations(self, *, service_type: str = "esim") -> list[dict[str, Any]]:
        now = utcnow()
        rows = self.session.scalars(
            select(FeaturedLocation)
            .where(
                FeaturedLocation.service_type == service_type,
                FeaturedLocation.enabled.is_(True),
                FeaturedLocation.is_popular.is_(True),
                or_(FeaturedLocation.starts_at.is_(None), FeaturedLocation.starts_at <= now),
                or_(FeaturedLocation.ends_at.is_(None), FeaturedLocation.ends_at > now),
            )
            .order_by(
                FeaturedLocation.updated_at.desc(),
                FeaturedLocation.created_at.desc(),
                FeaturedLocation.id.desc(),
            )
        ).all()

        latest_by_code: dict[str, FeaturedLocation] = {}
        for row in rows:
            key = str(row.code or "").strip().upper()
            if not key:
                continue
            if key not in latest_by_code:
                latest_by_code[key] = row

        deduped_rows = list(latest_by_code.values())
        deduped_rows.sort(
            key=lambda row: (
                int(row.sort_order or 0),
                str(row.name or ""),
                str(row.code or ""),
            )
        )

        result: list[dict[str, Any]] = []
        for row in deduped_rows:
            result.append(
                {
                    "code": row.code,
                    "name": row.name,
                    "serviceType": row.service_type,
                    "locationType": row.location_type,
                    "isPopular": bool(row.is_popular),
                    "enabled": bool(row.enabled),
                    "sortOrder": int(row.sort_order or 0),
                    "customFields": dict(row.custom_fields or {}),
                    "updatedAt": self._to_app_timezone(row.updated_at),
                }
            )
        return result

    def get_current_exchange_rate_settings(self) -> ExchangeRate | None:
        return self.get_active_exchange_rate(base_currency="USD", quote_currency="IQD")

    def get_global_esim_markup_percent(self, at_time: datetime | None = None) -> float:
        """Effective global eSIM markup %. Prefers a global eSIM pricing rule (the
        service-scoped engine — ready for future per-country/class/service rules);
        falls back to the legacy markup on the active USD->IQD exchange row during
        the transition so nothing breaks before the rule is seeded."""
        rule = self.get_best_pricing_rule(
            service_type="esim",
            package_code=None,
            country_code=None,
            provider_code=None,
            at_time=at_time,
        )
        if rule is not None and (rule.adjustment_type or "percent") == "percent":
            try:
                return max(float(rule.adjustment_value), 0.0)
            except (TypeError, ValueError):
                return 0.0
        return self._markup_percent_from_exchange(
            self.get_active_exchange_rate(base_currency="USD", quote_currency="IQD", at_time=at_time)
        )

    def get_display_currencies(self, at_time: datetime | None = None) -> list[dict[str, Any]]:
        """Universal currency set for display/conversion: every active CODE->IQD
        rate (pure `rate` = IQD per 1 unit) plus the IQD settlement base (rate 1).
        Presentation metadata comes from each row's custom_fields with defaults."""
        now = at_time or utcnow()
        rows = self.session.scalars(
            select(ExchangeRate)
            .where(
                ExchangeRate.quote_currency == "IQD",
                ExchangeRate.active.is_(True),
                ExchangeRate.effective_at <= now,
                or_(ExchangeRate.expires_at.is_(None), ExchangeRate.expires_at > now),
            )
            .order_by(ExchangeRate.effective_at.desc(), ExchangeRate.id.desc())
        ).all()
        newest_by_code: dict[str, ExchangeRate] = {}
        for row in rows:
            code = (row.base_currency or "").upper()
            if code and code != "IQD" and code not in newest_by_code:
                newest_by_code[code] = row
        currencies: list[dict[str, Any]] = [build_currency_meta("IQD", rate=1.0)]
        for code in sorted(newest_by_code):
            row = newest_by_code[code]
            currencies.append(build_currency_meta(code, rate=float(row.rate), custom_fields=row.custom_fields or {}))
        return currencies

    def quote_esim_sale_prices(
        self,
        items: list[dict[str, Any]],
        *,
        currency_code: str = "IQD",
        provider_code: str = "esim_access",
        at_time: datetime | None = None,
    ) -> dict[str, int]:
        """Batch-quote the sale price (minor units of `currency_code`) for catalog
        packages so the DISPLAYED price matches what checkout will charge. Applies
        the same engine as save_managed_order: provider cost → currency, best
        pricing rule (or the configured fallback markup), then best discount,
        rounded (IQD → nearest 250). Active rules are loaded once (no N+1).

        `items`: [{"packageCode", "countryCode"|None, "providerPriceMinor"}].
        """
        out: dict[str, int] = {}
        if not items:
            return out
        now = at_time or utcnow()
        rate_row = self.get_active_exchange_rate(base_currency="USD", quote_currency=currency_code, at_time=now)
        rate = rate_row.rate if rate_row is not None else 1.0
        markup_fallback = self._markup_percent_from_exchange(rate_row)
        pricing_rules = list(
            self.session.scalars(
                select(PricingRule).where(
                    PricingRule.service_type == "esim",
                    PricingRule.active.is_(True),
                    or_(PricingRule.starts_at.is_(None), PricingRule.starts_at <= now),
                    or_(PricingRule.ends_at.is_(None), PricingRule.ends_at > now),
                )
            ).all()
        )
        discount_rules = list(
            self.session.scalars(
                select(DiscountRule).where(
                    DiscountRule.service_type == "esim",
                    DiscountRule.active.is_(True),
                    or_(DiscountRule.starts_at.is_(None), DiscountRule.starts_at <= now),
                    or_(DiscountRule.ends_at.is_(None), DiscountRule.ends_at > now),
                )
            ).all()
        )
        is_iqd = (currency_code or "").upper() == "IQD"
        for item in items:
            pkg = item.get("packageCode")
            if not pkg:
                continue
            provider_minor = parse_provider_int(item.get("providerPriceMinor")) or 0
            country = (item.get("countryCode") or None)
            converted = int(round((provider_minor / ESIM_ACCESS_PRICE_UNIT) * rate))
            rule = _best_scoped_rule(pricing_rules, package_code=pkg, country_code=country, provider_code=provider_code)
            # 'absolute' = exact admin-set price: replaces cost+markup, not 250-rounded.
            is_absolute = rule is not None and rule.adjustment_type == "absolute"
            if is_absolute:
                total_before_discount = max(int(round(rule.adjustment_value)), 0)
            else:
                if rule is not None:
                    markup_minor = self._calculate_adjustment_minor(
                        adjustment_type=rule.adjustment_type, adjustment_value=rule.adjustment_value, basis_minor=converted
                    )
                elif markup_fallback > 0:
                    markup_minor = self._calculate_adjustment_minor(
                        adjustment_type="percent", adjustment_value=markup_fallback, basis_minor=converted
                    )
                else:
                    markup_minor = 0
                total_before_discount = converted + markup_minor
            drule = _best_scoped_rule(discount_rules, package_code=pkg, country_code=country, provider_code=provider_code)
            discount_minor = 0
            if drule is not None:
                basis = total_before_discount if drule.applies_to in {"item_total", "total_price", "booking_total"} else converted
                discount_minor = self._calculate_adjustment_minor(
                    adjustment_type=drule.discount_type, adjustment_value=drule.discount_value, basis_minor=basis
                )
            sale = max(total_before_discount - discount_minor, 0)
            if is_iqd and not is_absolute:
                sale = round_to_step(sale, IQD_ROUNDING_STEP)
            out[pkg] = sale
        return out

    def list_profiles_for_user(
        self,
        *,
        user_id: str,
    ) -> list[ESimProfile | ProfileInventoryRow]:
        profile_rows = self.session.scalars(
            select(ESimProfile)
            .options(joinedload(ESimProfile.order_item).joinedload(OrderItem.customer_order))
            .outerjoin(OrderItem, ESimProfile.order_item_id == OrderItem.id)
            .outerjoin(CustomerOrder, OrderItem.customer_order_id == CustomerOrder.id)
            .where(
                or_(
                    ESimProfile.user_id == user_id,
                    CustomerOrder.user_id == user_id,
                )
            )
            .order_by(ESimProfile.updated_at.desc(), ESimProfile.id.desc())
        ).all()

        deduped_profiles: dict[str, ESimProfile] = {}
        for profile in profile_rows:
            order_item = profile.order_item
            custom_fields = profile.custom_fields if isinstance(profile.custom_fields, dict) else {}
            provider_order_no = (
                order_item.provider_order_no
                if order_item is not None
                else custom_fields.get("providerOrderNo") or custom_fields.get("provider_order_no")
            )
            key = (
                (f"iccid:{profile.iccid.strip().upper()}" if profile.iccid and profile.iccid.strip() else None)
                or (f"esim:{profile.esim_tran_no.strip().upper()}" if profile.esim_tran_no and profile.esim_tran_no.strip() else None)
                or (f"order:{provider_order_no.strip().upper()}" if provider_order_no and provider_order_no.strip() else None)
                or (f"order_item:{profile.order_item_id}" if profile.order_item_id is not None else None)
                or f"profile:{profile.id}"
            )
            existing = deduped_profiles.get(key)
            if existing is None:
                deduped_profiles[key] = profile
                continue
            existing_ts = existing.updated_at or existing.created_at
            candidate_ts = profile.updated_at or profile.created_at
            if candidate_ts >= existing_ts:
                deduped_profiles[key] = profile

        merged_rows: list[ESimProfile | ProfileInventoryRow] = list(deduped_profiles.values())
        profile_order_item_ids = {
            int(profile.order_item_id)
            for profile in merged_rows
            if isinstance(profile, ESimProfile) and profile.order_item_id is not None
        }
        profile_provider_order_nos = {
            str(
                profile.order_item.provider_order_no
                if profile.order_item is not None
                else (
                    profile.custom_fields.get("providerOrderNo")
                    if isinstance(profile.custom_fields, dict)
                    else None
                )
                or (
                    profile.custom_fields.get("provider_order_no")
                    if isinstance(profile.custom_fields, dict)
                    else None
                )
            ).strip().upper()
            for profile in merged_rows
            if isinstance(profile, ESimProfile)
            and (
                (profile.order_item is not None and profile.order_item.provider_order_no)
                or (isinstance(profile.custom_fields, dict) and (profile.custom_fields.get("providerOrderNo") or profile.custom_fields.get("provider_order_no")))
            )
            and str(
                profile.order_item.provider_order_no
                if profile.order_item is not None
                else (
                    profile.custom_fields.get("providerOrderNo")
                    if isinstance(profile.custom_fields, dict)
                    else None
                )
                or (
                    profile.custom_fields.get("provider_order_no")
                    if isinstance(profile.custom_fields, dict)
                    else None
                )
            ).strip()
        }

        order_items = self.session.scalars(
            select(OrderItem)
            .options(joinedload(OrderItem.customer_order))
            .join(CustomerOrder, OrderItem.customer_order_id == CustomerOrder.id)
            .where(
                CustomerOrder.user_id == user_id,
                OrderItem.service_type == "esim",
            )
            .order_by(
                func.coalesce(OrderItem.booked_at, OrderItem.created_at).desc(),
                OrderItem.id.desc(),
            )
        ).all()

        for order_item in order_items:
            if order_item.id in profile_order_item_ids:
                continue
            provider_order_no = str(order_item.provider_order_no or "").strip().upper()
            if provider_order_no and provider_order_no in profile_provider_order_nos:
                continue
            merged_rows.append(self._build_fallback_profile_inventory_row(order_item=order_item))

        def _sort_timestamp(row: ESimProfile | ProfileInventoryRow) -> datetime:
            if isinstance(row, ESimProfile):
                order_item = row.order_item
                customer_order = order_item.customer_order if order_item is not None else None
                return (
                    (order_item.booked_at if order_item is not None else None)
                    or (customer_order.booked_at if customer_order is not None else None)
                    or row.created_at
                )
            order_item = row.order_item
            customer_order = order_item.customer_order if order_item is not None else None
            return (
                (order_item.booked_at if order_item is not None else None)
                or (customer_order.booked_at if customer_order is not None else None)
                or row.created_at
            )

        merged_rows.sort(
            key=lambda row: (_sort_timestamp(row), row.updated_at, str(row.id)),
            reverse=True,
        )
        return merged_rows

    def add_event(
        self,
        *,
        customer_order: CustomerOrder | None,
        order_item: OrderItem | None,
        profile: ESimProfile | None,
        service_type: str | None,
        event_type: str,
        source: str | None,
        actor_type: str | None,
        actor_phone: str | None,
        platform_code: str | None,
        status_before: str | None,
        status_after: str | None,
        note: str | None,
        payload: dict[str, Any],
    ) -> ESimLifecycleEvent:
        event = ESimLifecycleEvent(
            customer_order=customer_order,
            order_item=order_item,
            profile=profile,
            service_type=service_type,
            event_type=event_type,
            source=source,
            actor_type=actor_type,
            actor_phone=actor_phone,
            platform_code=platform_code,
            status_before=status_before,
            status_after=status_after,
            note=note,
            event_timestamp=utcnow(),
            payload=payload,
        )
        self.session.add(event)
        self.session.flush()
        return event

    # ── Saved travelers ──────────────────────────────────────────────
    def list_travelers(self, *, user_id: str) -> list["AppUserTraveler"]:
        return self.session.scalars(
            select(AppUserTraveler)
            .where(AppUserTraveler.user_id == user_id)
            .order_by(AppUserTraveler.created_at.asc(), AppUserTraveler.id.asc())
        ).all()

    def get_traveler(self, *, traveler_id: int, user_id: str) -> "AppUserTraveler | None":
        return self.session.scalar(
            select(AppUserTraveler).where(
                AppUserTraveler.id == traveler_id,
                AppUserTraveler.user_id == user_id,
            )
        )

    def add_traveler(
        self,
        *,
        user_id: str,
        name: str,
        relation: str | None = None,
        dob: str | None = None,
    ) -> "AppUserTraveler":
        row = AppUserTraveler(
            user_id=user_id,
            name=name.strip(),
            relation=(relation or "").strip() or None,
            dob=(dob or "").strip() or None,
        )
        self.session.add(row)
        self.session.commit()
        self.session.refresh(row)
        return row

    def update_traveler(
        self,
        row: "AppUserTraveler",
        *,
        name: str | None = None,
        relation: str | None = None,
        dob: str | None = None,
    ) -> "AppUserTraveler":
        if name is not None:
            row.name = name.strip()
        if relation is not None:
            row.relation = relation.strip() or None
        if dob is not None:
            row.dob = dob.strip() or None
        self.session.commit()
        self.session.refresh(row)
        return row

    def delete_traveler(self, row: "AppUserTraveler") -> None:
        self.session.delete(row)
        self.session.commit()
