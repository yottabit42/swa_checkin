"""Diagnostic Logging configuration for Southwest Airlines Check-In with PII Redaction."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
from typing import Optional

MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MiB
BACKUP_COUNT = 3

_FALLBACK_PATTERNS = [
    (
        re.compile(
            r'(["\']?(?:confirmationNumber|confirmation_number|recordLocator|pnr)["\']?\s*[:=]\s*["\']?)([A-Z0-9]{6})(["\']?)',
            re.IGNORECASE,
        ),
        lambda m: f"{m.group(1)}{m.group(2)[:2]}***{m.group(2)[-1]}{m.group(3)}",
    ),
    (
        re.compile(
            r'(["\']?(?:passengerFirstName|passengerLastName|first_name|last_name|firstName|lastName)["\']?\s*[:=]\s*["\']?)([^"\',}\n\r]+)(["\']?)',
            re.IGNORECASE,
        ),
        r"\1[REDACTED_NAME]\3",
    ),
    (
        re.compile(
            r'(\b(?:APP_PASSWORD_HASH|DATA_ENCRYPTION_PASSWORD|CLOUDFLARE_TUNNEL_TOKEN|CLOUDFLARE_API_TOKEN|VAPID_PRIVATE_KEY|Authorization|Cookie|X-CSRF-Token)\s*[:=]\s*)([^\s,;]+)',
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
]


class _FallbackRedactingFilter(logging.Filter):
    """Standalone fallback redaction filter used only if app.redaction is unavailable."""

    @staticmethod
    def _scrub(text: str) -> str:
        result = text
        for pattern, repl in _FALLBACK_PATTERNS:
            result = pattern.sub(repl, result)
        return result

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            record.msg = self._scrub(rendered)
            record.args = None
        except Exception:
            try:
                record.msg = self._scrub(str(record.msg))
                record.args = None
            except Exception:
                pass
        return True


def _build_redacting_filter() -> logging.Filter:
    """Returns app.redaction.RedactingFilter when available, with standalone fallback."""
    try:
        from app.redaction import RedactingFilter

        return RedactingFilter()
    except Exception:
        return _FallbackRedactingFilter()


def _redact_text(text: str) -> str:
    """Redacts text via app.redaction.get_redactor() when available, with standalone fallback."""
    try:
        from app.redaction import get_redactor

        return get_redactor().redact(text)
    except Exception:
        return _FallbackRedactingFilter._scrub(text)


def get_log_file(log_dir: Optional[Path] = None) -> Path:
    """Resolves the active rotating log file path under DATA_DIR/logs/app.log."""
    if log_dir is not None:
        return Path(log_dir) / "app.log"
    data_dir = Path(os.environ.get("DATA_DIR", "./data"))
    return data_dir / "logs" / "app.log"


LOG_FILE: Path = get_log_file()
_is_configured = False
_active_log_file: Optional[Path] = None


def setup_diagnostic_logging(
    log_level: int = logging.DEBUG,
    log_dir: Optional[Path] = None,
    force: bool = False,
) -> logging.Logger:
    """Configures centralized rotating file logging with mandatory PII redaction."""
    global _is_configured, LOG_FILE, _active_log_file

    root_logger = logging.getLogger("swa_checkin")
    target_log_file = get_log_file(log_dir=log_dir)

    if _is_configured and not force and _active_log_file == target_log_file:
        # Ensure real RedactingFilter is upgraded if app.redaction became importable later
        _upgrade_redacting_filters(root_logger)
        return root_logger

    # Clean up existing handlers when reconfiguring
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    for flt in list(root_logger.filters):
        root_logger.removeFilter(flt)

    root_logger.setLevel(log_level)
    root_logger.propagate = False

    redacting_filter = _build_redacting_filter()
    root_logger.addFilter(redacting_filter)

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] [%(name)s:%(lineno)d] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    LOG_FILE = target_log_file
    _active_log_file = target_log_file

    file_handler_attached = False
    try:
        target_log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            target_log_file,
            maxBytes=MAX_LOG_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redacting_filter)
        root_logger.addHandler(file_handler)
        file_handler_attached = True
    except OSError:
        # Read-only or unwritable log directory -> graceful fallback to stderr StreamHandler
        file_handler_attached = False

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setLevel(logging.DEBUG if not file_handler_attached else logging.INFO)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redacting_filter)
    root_logger.addHandler(stream_handler)

    _is_configured = True
    root_logger.info(
        "SESSION STARTED AT %s (file_logging=%s)",
        datetime.now(timezone.utc).isoformat(),
        file_handler_attached,
    )
    return root_logger


def _upgrade_redacting_filters(root_logger: logging.Logger) -> None:
    """Replaces fallback filter with app.redaction.RedactingFilter if now available."""
    try:
        from app.redaction import RedactingFilter
    except Exception:
        return

    if any(isinstance(f, RedactingFilter) for f in root_logger.filters):
        return

    real_filter = RedactingFilter()
    for flt in list(root_logger.filters):
        if isinstance(flt, _FallbackRedactingFilter):
            root_logger.removeFilter(flt)
    root_logger.addFilter(real_filter)

    for handler in root_logger.handlers:
        for flt in list(handler.filters):
            if isinstance(flt, _FallbackRedactingFilter):
                handler.removeFilter(flt)
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(real_filter)


def get_logger(name: Optional[str] = None) -> logging.Logger:
    """Gets a named logger inheriting from the root swa_checkin logger."""
    if not _is_configured:
        setup_diagnostic_logging()
    else:
        _upgrade_redacting_filters(logging.getLogger("swa_checkin"))
    if name:
        return logging.getLogger(f"swa_checkin.{name}")
    return logging.getLogger("swa_checkin")


def read_recent_logs(lines: int = 100, log_dir: Optional[Path] = None) -> str:
    """Reads the last N lines of the active log file and returns redacted output."""
    log_path = get_log_file(log_dir=log_dir) if log_dir is not None else (_active_log_file or get_log_file())
    if not log_path.exists():
        return "No diagnostic log file found."
    try:
        safe_lines = max(1, min(int(lines), 2000))
        content = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        recent = content[-safe_lines:] if len(content) > safe_lines else content
        return _redact_text("\n".join(recent))
    except Exception as e:
        return f"Error reading log file: {e}"
