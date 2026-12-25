"""Zero-PII Web Push notification service backed by pywebpush and encrypted VAPID keys."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

import pywebpush
from py_vapid import Vapid

from app.config import Settings
from app.database import EncryptedDatabase
from app.redaction import get_redactor

logger = logging.getLogger("swa_checkin.push")

# Extra zero-PII guard for outbound push notifications:
# Matches standalone 6-char uppercase alphanumeric PNR-like tokens containing both letters & digits
# (e.g. DRY123, AB12C7, BB6YO7) as well as masked PNR artifacts (e.g. AB***7).
_PNR_LIKE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?=[A-Z0-9]{6}(?![A-Za-z0-9]))(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*[0-9])[A-Z0-9]{6}"
)
_MASKED_PNR_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z0-9]{2}\*\*\*[A-Z0-9](?![A-Za-z0-9])")


def _scrub_push_text(text: str) -> str:
    """Scrub all registered PII, secrets, and any stray 6-char PNR-like tokens."""
    if not isinstance(text, str):
        return ""
    cleaned = get_redactor().redact(text)
    cleaned = _MASKED_PNR_RE.sub("[REDACTED]", cleaned)
    cleaned = _PNR_LIKE_TOKEN_RE.sub("[REDACTED]", cleaned)
    return cleaned


class WebPushService:
    """Sends zero-PII Web Push notifications to subscribed browsers."""

    def __init__(self, db: EncryptedDatabase, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    def get_public_key(self) -> str:
        """Return the base64url-encoded VAPID public applicationServerKey."""
        public_key, _ = self.db.get_or_create_vapid_keys()
        return public_key

    @staticmethod
    def _load_vapid(private_key_str: str) -> Vapid:
        """Load a py_vapid.Vapid instance from PEM or raw/DER base64url string."""
        cleaned = (private_key_str or "").strip()
        if cleaned.startswith("-----BEGIN "):
            return Vapid.from_pem(cleaned.encode("ascii"))
        return Vapid.from_string(private_key=cleaned)

    def _send_single(
        self,
        subscription: dict[str, Any],
        payload_json: str,
        vapid_key: Vapid,
    ) -> str:
        """Send a single Web Push payload synchronously (invoked via asyncio.to_thread)."""
        sub_info = {
            "endpoint": subscription["endpoint"],
            "keys": {
                "p256dh": subscription["p256dh"],
                "auth": subscription["auth"],
            },
        }
        try:
            pywebpush.webpush(
                subscription_info=sub_info,
                data=payload_json,
                vapid_private_key=vapid_key,
                vapid_claims={"sub": self.settings.vapid_subject},
                ttl=3600,
            )
            return "sent"
        except pywebpush.WebPushException as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code in (404, 410):
                self.db.delete_push_subscription(subscription["endpoint"])
                return "expired"
            logger.warning("Web Push delivery failed (HTTP %s).", status_code)
            return "failed"
        except Exception as exc:
            logger.warning("Web Push delivery error: %s", type(exc).__name__)
            return "failed"

    async def send_notification(
        self,
        title: str,
        body: str,
        tag: str = "swa-checkin",
        url: str = "/",
    ) -> dict[str, int]:
        """Broadcast a zero-PII notification to all registered Web Push subscriptions."""
        safe_title = _scrub_push_text(title)
        safe_body = _scrub_push_text(body)
        safe_tag = _scrub_push_text(tag or "swa-checkin")
        safe_url = url if isinstance(url, str) and url.startswith("/") else "/"

        subscriptions = self.db.list_push_subscriptions()
        if not subscriptions:
            return {"sent": 0, "failed": 0, "expired_removed": 0, "total": 0}

        _, private_pem = self.db.get_or_create_vapid_keys()
        vapid_key = self._load_vapid(private_pem)
        payload_json = json.dumps(
            {
                "title": safe_title,
                "body": safe_body,
                "tag": safe_tag,
                "url": safe_url,
            }
        )

        sent = 0
        failed = 0
        expired_removed = 0

        for sub in subscriptions:
            outcome = await asyncio.to_thread(
                self._send_single, sub, payload_json, vapid_key
            )
            if outcome == "sent":
                sent += 1
            elif outcome == "expired":
                expired_removed += 1
            else:
                failed += 1

        return {
            "sent": sent,
            "failed": failed,
            "expired_removed": expired_removed,
            "total": len(subscriptions),
        }
