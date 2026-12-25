"""Thread-safe PII and secret redaction for logs, errors, and outbound messages."""

from __future__ import annotations

import logging
import re
import threading
import traceback
from typing import Optional

from app.crypto import mask_pnr

# Unstructured / fallback patterns for sensitive fields and credentials.
_PNR_KV_RE = re.compile(
    r"(?i)\b(confirmationNumber|confirmation_number|recordLocator|record_locator|pnr)"
    r"([\"']?\s*[=:]\s*)([\"']?)([A-Za-z0-9]{6})\3"
)
_NAME_QUOTED_KV_RE = re.compile(
    r"(?i)\b(firstName|first_name|lastName|last_name|passengerName|passenger_name)"
    r"([\"']?\s*[=:]\s*)([\"'])([^\"'\r\n]+)\3"
)
_NAME_UNQUOTED_KV_RE = re.compile(
    r"(?i)\b(firstName|first_name|lastName|last_name)"
    r"([\"']?\s*[=:]\s*)(?![\"']|\[REDACTED_NAME\])([^\s\"',;&}\]]+)"
)
_ENV_SECRET_RE = re.compile(
    r"(?i)\b(APP_PASSWORD_HASH|DATA_ENCRYPTION_PASSWORD|CLOUDFLARE_TUNNEL_TOKEN|"
    r"CLOUDFLARE_API_TOKEN|VAPID_PRIVATE_KEY|PASSWORD|API_TOKEN|API_KEY|"
    r"SESSION_TOKEN|AUTHORIZATION)([\"']?\s*[=:]\s*)([\"']?)"
    r"((?:Bearer|Basic)\s+)?([^\s\"'\r\n,;]+)\3"
)
_ARGON2_HASH_RE = re.compile(r"\$argon2(?:id|i|d)\$[^\s\"',;]+")
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9\-._~+/]+=*)")
_SESSION_COOKIE_RE = re.compile(r"(__Host-swa_session|swa_session)=([^\s;,\"']+)")
_PRIVATE_KEY_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)


class SensitiveRedactor:
    """Thread-safe registry of known PNRs, passenger names, and secrets to scrub from text."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pnrs: set[str] = set()
        self._names: set[str] = set()
        self._secrets: set[str] = set()

    def register_pnr(self, pnr: str) -> None:
        clean = (pnr or "").strip().upper()
        if len(clean) >= 4:
            with self._lock:
                self._pnrs.add(clean)

    def register_name(self, first: str, last: str) -> None:
        f_clean = (first or "").strip()
        l_clean = (last or "").strip()
        with self._lock:
            if f_clean and l_clean:
                self._names.add(f"{f_clean} {l_clean}")
                self._names.add(f"{l_clean}, {f_clean}")
            if len(f_clean) >= 2:
                self._names.add(f_clean)
            if len(l_clean) >= 2:
                self._names.add(l_clean)

    def register_secret(self, secret: str) -> None:
        if isinstance(secret, str) and len(secret) >= 6:
            with self._lock:
                self._secrets.add(secret)

    def clear(self) -> None:
        with self._lock:
            self._pnrs.clear()
            self._names.clear()
            self._secrets.clear()

    def redact(self, text: str) -> str:
        """Scrub all registered secrets, PNRs, names, and common sensitive patterns."""
        if not isinstance(text, str) or not text:
            return text

        with self._lock:
            secrets_snapshot = sorted(self._secrets, key=len, reverse=True)
            pnrs_snapshot = sorted(self._pnrs, key=len, reverse=True)
            names_snapshot = sorted(self._names, key=len, reverse=True)

        result = text

        # 1. PEM private keys & registered secrets
        result = _PRIVATE_KEY_PEM_RE.sub("[REDACTED_PRIVATE_KEY]", result)
        for secret in secrets_snapshot:
            if secret in result:
                result = result.replace(secret, "[REDACTED]")

        # 2. Registered PNRs (case-insensitive, alphanumeric-bounded)
        for pnr in pnrs_snapshot:
            masked = mask_pnr(pnr)
            pattern = re.compile(
                rf"(?<![A-Za-z0-9]){re.escape(pnr)}(?![A-Za-z0-9])",
                re.IGNORECASE,
            )
            result = pattern.sub(masked, result)

        # 3. Registered names (longest first, word-bounded, case-insensitive)
        for name in names_snapshot:
            pattern = re.compile(
                rf"(?<!\w){re.escape(name)}(?!\w)",
                re.IGNORECASE,
            )
            result = pattern.sub("[REDACTED_NAME]", result)

        # 4. Fallback regex scrubbers for unstructured fields and env secrets
        result = _PNR_KV_RE.sub(
            lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{mask_pnr(m.group(4))}{m.group(3)}",
            result,
        )
        result = _NAME_QUOTED_KV_RE.sub(
            r"\1\2\3[REDACTED_NAME]\3",
            result,
        )
        result = _NAME_UNQUOTED_KV_RE.sub(
            r"\1\2[REDACTED_NAME]",
            result,
        )
        result = _ARGON2_HASH_RE.sub("[REDACTED]", result)
        result = _BEARER_RE.sub(r"\1[REDACTED]", result)
        result = _ENV_SECRET_RE.sub(
            lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{m.group(4) or ''}[REDACTED]{m.group(3)}",
            result,
        )
        result = _SESSION_COOKIE_RE.sub(r"\1=[REDACTED]", result)

        return result


_GLOBAL_REDACTOR = SensitiveRedactor()


def get_redactor() -> SensitiveRedactor:
    """Return the process-wide thread-safe SensitiveRedactor singleton."""
    return _GLOBAL_REDACTOR


class RedactingFilter(logging.Filter):
    """Logging filter that redacts sensitive PII and secrets from log records."""

    def __init__(self, redactor: Optional[SensitiveRedactor] = None) -> None:
        super().__init__()
        self._redactor = redactor or get_redactor()

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.args:
                try:
                    formatted = record.getMessage()
                    record.msg = self._redactor.redact(formatted)
                    record.args = None
                except Exception:
                    record.msg = self._redactor.redact(str(record.msg))
                    if isinstance(record.args, tuple):
                        record.args = tuple(
                            self._redactor.redact(a) if isinstance(a, str) else a
                            for a in record.args
                        )
                    elif isinstance(record.args, dict):
                        record.args = {
                            k: (self._redactor.redact(v) if isinstance(v, str) else v)
                            for k, v in record.args.items()
                        }
            elif isinstance(record.msg, str):
                record.msg = self._redactor.redact(record.msg)
            else:
                record.msg = self._redactor.redact(str(record.msg))

            if record.exc_text:
                record.exc_text = self._redactor.redact(record.exc_text)
            elif record.exc_info:
                formatted_exc = "".join(traceback.format_exception(*record.exc_info)).rstrip()
                record.exc_text = self._redactor.redact(formatted_exc)
        except Exception:
            # Never break application logging on unexpected record payloads.
            pass
        return True
