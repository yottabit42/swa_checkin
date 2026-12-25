"""Application configuration and strict secret validation."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

from app.redaction import get_redactor

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}

_cached_settings: Optional["Settings"] = None


def _parse_bool(raw: Optional[str], default: bool, name: str) -> bool:
    if raw is None or raw.strip() == "":
        return default
    lowered = raw.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise ValueError(f"Invalid boolean value for {name}.")


def _parse_int(raw: Optional[str], default: int, name: str) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer value for {name}.") from exc


def _validate_argon2id_phc(value: str) -> None:
    """Validate that value is a well-formed Argon2id PHC string without echoing it."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            "APP_PASSWORD_HASH is required and must be a valid Argon2id PHC hash."
        )
    parts = value.strip().split("$")
    # Expected format: $argon2id$v=19$m=...,t=...,p=...$<salt>$<hash>
    if (
        len(parts) != 6
        or parts[0] != ""
        or parts[1] != "argon2id"
        or not parts[2].startswith("v=")
        or not parts[3]
        or not parts[4]
        or not parts[5]
    ):
        raise ValueError(
            "APP_PASSWORD_HASH is malformed; expected an Argon2id PHC string ($argon2id$...)."
        )


def _normalize_domain(domain: str) -> str:
    clean = (domain or "").strip()
    for prefix in ("https://", "http://"):
        if clean.lower().startswith(prefix):
            clean = clean[len(prefix) :]
            break
    return clean.rstrip("/")


@dataclass
class Settings:
    """Runtime settings for the SWA Check-in web application."""

    app_password_hash: str
    data_encryption_password: str
    data_dir: Path = Path("/data")
    cookie_secure: bool = True
    trust_cf_headers: bool = True
    cf_access_team_domain: str = ""
    cf_access_aud: str = ""
    retention_days: int = 7
    allow_debug_screenshots: bool = False
    public_origin: str = "https://swa.example.com"
    vapid_subject: str = "mailto:admin@example.com"
    session_idle_seconds: int = 86400
    session_max_seconds: int = 604800

    def __post_init__(self) -> None:
        if isinstance(self.data_dir, str):
            self.data_dir = Path(self.data_dir)

        _validate_argon2id_phc(self.app_password_hash)
        self.app_password_hash = self.app_password_hash.strip()

        if (
            not isinstance(self.data_encryption_password, str)
            or len(self.data_encryption_password) < 16
        ):
            raise ValueError(
                "DATA_ENCRYPTION_PASSWORD is required and must be at least 16 characters long."
            )

        self.cf_access_team_domain = _normalize_domain(self.cf_access_team_domain)
        self.cf_access_aud = (self.cf_access_aud or "").strip()
        self.public_origin = (self.public_origin or "https://swa.example.com").strip().rstrip("/")
        vapid_sub = (self.vapid_subject or "mailto:admin@example.com").strip()
        if "@" in vapid_sub and not vapid_sub.lower().startswith(("mailto:", "https://", "http://")):
            vapid_sub = f"mailto:{vapid_sub}"
        self.vapid_subject = vapid_sub

        if self.retention_days < 1:
            raise ValueError("RETENTION_DAYS must be at least 1.")
        if self.session_idle_seconds < 1:
            raise ValueError("SESSION_IDLE_SECONDS must be positive.")
        if self.session_max_seconds < self.session_idle_seconds:
            raise ValueError(
                "SESSION_MAX_SECONDS must be greater than or equal to SESSION_IDLE_SECONDS."
            )

        # Register secrets in the global log redactor as defense-in-depth.
        redactor = get_redactor()
        redactor.register_secret(self.data_encryption_password)
        redactor.register_secret(self.app_password_hash)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "swa.db"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def screenshot_dir(self) -> Path:
        return self.data_dir / "screenshots"

    def __repr__(self) -> str:
        return (
            "Settings("
            f"data_dir={self.data_dir!r}, "
            f"cookie_secure={self.cookie_secure!r}, "
            f"trust_cf_headers={self.trust_cf_headers!r}, "
            f"cf_access_enabled={bool(self.cf_access_team_domain and self.cf_access_aud)!r}, "
            f"retention_days={self.retention_days!r}, "
            f"allow_debug_screenshots={self.allow_debug_screenshots!r}, "
            f"public_origin={self.public_origin!r}"
            ")"
        )


def load_settings(env: Optional[Mapping[str, str]] = None) -> Settings:
    """Load and validate application settings from environment variables."""
    source = os.environ if env is None else env

    return Settings(
        app_password_hash=source.get("APP_PASSWORD_HASH", ""),
        data_encryption_password=source.get("DATA_ENCRYPTION_PASSWORD", ""),
        data_dir=Path(source.get("DATA_DIR") or "/data"),
        cookie_secure=_parse_bool(source.get("COOKIE_SECURE"), True, "COOKIE_SECURE"),
        trust_cf_headers=_parse_bool(
            source.get("TRUST_CF_HEADERS"), True, "TRUST_CF_HEADERS"
        ),
        cf_access_team_domain=source.get("CF_ACCESS_TEAM_DOMAIN", ""),
        cf_access_aud=source.get("CF_ACCESS_AUD", ""),
        retention_days=_parse_int(source.get("RETENTION_DAYS"), 7, "RETENTION_DAYS"),
        allow_debug_screenshots=_parse_bool(
            source.get("ALLOW_DEBUG_SCREENSHOTS"), False, "ALLOW_DEBUG_SCREENSHOTS"
        ),
        public_origin=source.get("PUBLIC_ORIGIN") or "https://swa.example.com",
        vapid_subject=source.get("VAPID_SUBJECT") or "mailto:admin@example.com",
        session_idle_seconds=_parse_int(
            source.get("SESSION_IDLE_SECONDS"), 86400, "SESSION_IDLE_SECONDS"
        ),
        session_max_seconds=_parse_int(
            source.get("SESSION_MAX_SECONDS"), 604800, "SESSION_MAX_SECONDS"
        ),
    )


def get_settings() -> Settings:
    """Return cached application settings, loading from os.environ on first call."""
    global _cached_settings
    if _cached_settings is None:
        _cached_settings = load_settings()
    return _cached_settings


def reset_settings_cache() -> None:
    """Clear the cached Settings singleton (primarily for testing)."""
    global _cached_settings
    _cached_settings = None
