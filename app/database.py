"""Encrypted SQLite storage layer with AES-256-GCM field encryption and AAD binding."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.crypto import FieldCipher, derive_key, mask_name, mask_pnr
from app.redaction import get_redactor

DEFAULT_APP_SETTINGS: dict[str, Any] = {
    "default_timezone": "America/Chicago",
    "default_engine": "browser",
    "default_poll_interval_seconds": 0.5,
    "default_max_poll_seconds": 30.0,
    "allow_debug_screenshots": False,
}

_ALLOWED_APP_SETTING_KEYS = set(DEFAULT_APP_SETTINGS.keys())

_ALLOWED_TRIP_UPDATE_FIELDS = {
    "label",
    "checkin_time_str",
    "timezone",
    "target_epoch",
    "engine_type",
    "lead_time_seconds",
    "poll_interval_seconds",
    "max_poll_seconds",
    "status",
    "is_dry_run",
    "completed_at",
    "purge_after",
}

_TERMINAL_TRIP_STATUSES = ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED")


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _chmod_0600(path: Path) -> None:
    try:
        if path.exists():
            os.chmod(path, 0o600)
    except OSError:
        pass


def _mask_full_name_str(full_name: str) -> str:
    clean = (full_name or "").strip()
    if not clean:
        return ""
    tokens = clean.split()
    if len(tokens) == 1:
        return mask_name(tokens[0], "")
    return mask_name(tokens[0], tokens[-1])


def _normalize_boarding_pass(bp: Any) -> dict[str, Any]:
    if hasattr(bp, "model_dump"):
        data = bp.model_dump()
    elif isinstance(bp, dict):
        data = dict(bp)
    else:
        data = {}

    if "position_str" not in data or not data["position_str"]:
        group = data.get("boarding_group")
        pos = data.get("boarding_position")
        if group and pos:
            if str(group).isdigit() or len(str(group)) > 1:
                data["position_str"] = f"Group {group} (Seat {pos})"
            else:
                data["position_str"] = f"{group}{pos}"
        elif group:
            data["position_str"] = f"Group {group}" if str(group).isdigit() else str(group)
        elif pos:
            data["position_str"] = f"Seat {pos}"
        else:
            data["position_str"] = "Confirmed"
    return data


def _progressive_lockout_seconds(failures: int) -> int:
    if failures >= 20:
        return 86400
    if failures >= 10:
        return 1800
    if failures >= 5:
        return 300
    return 0


class EncryptedDatabase:
    """Thread-safe SQLite database with AES-256-GCM encryption for all sensitive columns."""

    def __init__(self, db_path: Path, encryption_password: str) -> None:
        if not isinstance(encryption_password, str) or not encryption_password:
            raise ValueError("DATA_ENCRYPTION_PASSWORD must be a non-empty string.")

        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row

        try:
            self._configure_pragmas()
            self._init_schema()
            self.cipher = self._init_or_verify_vault(encryption_password)
            _chmod_0600(self.db_path)
            _chmod_0600(Path(f"{self.db_path}-wal"))
            _chmod_0600(Path(f"{self.db_path}-shm"))
            get_redactor().register_secret(encryption_password)
            self._register_existing_pii_in_redactor()
        except Exception:
            self._conn.close()
            raise

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def _configure_pragmas(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA secure_delete = ON;")
            self._conn.execute("PRAGMA synchronous = NORMAL;")

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value BLOB NOT NULL
                );

                CREATE TABLE IF NOT EXISTS trips (
                    id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    checkin_time_str TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    target_epoch REAL NOT NULL,
                    engine_type TEXT NOT NULL DEFAULT 'browser',
                    lead_time_seconds REAL NOT NULL DEFAULT 0.0,
                    poll_interval_seconds REAL NOT NULL DEFAULT 0.5,
                    max_poll_seconds REAL NOT NULL DEFAULT 30.0,
                    status TEXT NOT NULL DEFAULT 'SCHEDULED',
                    is_dry_run INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    completed_at REAL,
                    purge_after REAL
                );

                CREATE TABLE IF NOT EXISTS reservations (
                    id TEXT PRIMARY KEY,
                    trip_id TEXT NOT NULL,
                    pnr_enc BLOB NOT NULL,
                    pnr_masked TEXT NOT NULL,
                    first_name_enc BLOB NOT NULL,
                    last_name_enc BLOB NOT NULL,
                    name_masked TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'IDLE',
                    last_message TEXT,
                    boarding_passes_enc BLOB,
                    checked_in_at REAL,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (trip_id) REFERENCES trips(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_reservations_trip_id
                    ON reservations(trip_id);

                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    csrf_token TEXT NOT NULL,
                    ip TEXT NOT NULL,
                    user_agent TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    idle_expires_at REAL NOT NULL,
                    max_expires_at REAL NOT NULL,
                    idle_seconds INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auth_lockouts (
                    key TEXT PRIMARY KEY,
                    failures INTEGER NOT NULL DEFAULT 0,
                    locked_until REAL NOT NULL DEFAULT 0,
                    first_failure_at REAL NOT NULL DEFAULT 0,
                    last_failure_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    id TEXT PRIMARY KEY,
                    endpoint_hash TEXT UNIQUE NOT NULL,
                    endpoint_enc BLOB NOT NULL,
                    p256dh_enc BLOB NOT NULL,
                    auth_enc BLOB NOT NULL,
                    user_agent TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS screenshots (
                    id TEXT PRIMARY KEY,
                    trip_id TEXT NOT NULL,
                    reservation_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    FOREIGN KEY (trip_id) REFERENCES trips(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_screenshots_trip_id
                    ON screenshots(trip_id);
                CREATE INDEX IF NOT EXISTS idx_screenshots_expires_at
                    ON screenshots(expires_at);
                """
            )
            self._conn.commit()

    def _init_or_verify_vault(self, encryption_password: str) -> FieldCipher:
        with self._lock:
            salt_row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'kdf_salt'"
            ).fetchone()
            sentinel_row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'key_sentinel'"
            ).fetchone()

            if salt_row is None and sentinel_row is None:
                salt = os.urandom(16)
                key = derive_key(encryption_password, salt)
                cipher = FieldCipher(key)
                sentinel = cipher.make_sentinel()
                self._conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('kdf_salt', ?)",
                    (sqlite3.Binary(salt),),
                )
                self._conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('key_sentinel', ?)",
                    (sqlite3.Binary(sentinel),),
                )
                self._conn.commit()
                return cipher

            if salt_row is None or sentinel_row is None:
                raise ValueError(
                    "Database encryption metadata is corrupted (missing salt or sentinel)."
                )

            salt = bytes(salt_row["value"])
            sentinel = bytes(sentinel_row["value"])
            key = derive_key(encryption_password, salt)
            cipher = FieldCipher(key)
            if not cipher.verify_sentinel(sentinel):
                raise ValueError(
                    "Invalid DATA_ENCRYPTION_PASSWORD: vault key verification failed."
                )
            return cipher

    def _register_existing_pii_in_redactor(self) -> None:
        redactor = get_redactor()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, pnr_enc, first_name_enc, last_name_enc FROM reservations"
            ).fetchall()
            for row in rows:
                res_id = row["id"]
                pnr = self.cipher.decrypt_str(
                    bytes(row["pnr_enc"]), f"reservations:{res_id}:pnr"
                )
                first = self.cipher.decrypt_str(
                    bytes(row["first_name_enc"]), f"reservations:{res_id}:first_name"
                )
                last = self.cipher.decrypt_str(
                    bytes(row["last_name_enc"]), f"reservations:{res_id}:last_name"
                )
                redactor.register_pnr(pnr)
                redactor.register_name(first, last)

            vapid_priv_row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'vapid_private_key_enc'"
            ).fetchone()
            if vapid_priv_row is not None:
                priv_pem = self.cipher.decrypt_str(
                    bytes(vapid_priv_row["value"]), "meta:vapid_private_key"
                )
                redactor.register_secret(priv_pem)

    # ------------------------------------------------------------------
    # Internal row deserialization helpers
    # ------------------------------------------------------------------

    def _decrypt_boarding_passes(
        self, res_id: str, blob: Optional[bytes], include_decrypted_names: bool
    ) -> list[dict[str, Any]]:
        if not blob:
            return []
        raw_json = self.cipher.decrypt_str(
            bytes(blob), f"reservations:{res_id}:boarding_passes"
        )
        items = json.loads(raw_json)
        if not isinstance(items, list):
            return []
        result: list[dict[str, Any]] = []
        for item in items:
            normalized = _normalize_boarding_pass(item)
            if not include_decrypted_names and normalized.get("passenger_name"):
                normalized["passenger_name"] = _mask_full_name_str(
                    str(normalized["passenger_name"])
                )
            result.append(normalized)
        return result

    def _deserialize_reservation(
        self, row: sqlite3.Row, include_decrypted_pnr: bool
    ) -> dict[str, Any]:
        res_id = row["id"]
        item: dict[str, Any] = {
            "id": res_id,
            "trip_id": row["trip_id"],
            "pnr_masked": row["pnr_masked"],
            "name_masked": row["name_masked"],
            "status": row["status"],
            "last_message": row["last_message"],
            "boarding_passes": self._decrypt_boarding_passes(
                res_id, row["boarding_passes_enc"], include_decrypted_pnr
            ),
            "checked_in_at": row["checked_in_at"],
            "created_at": row["created_at"],
        }
        if include_decrypted_pnr:
            item["confirmation_number"] = self.cipher.decrypt_str(
                bytes(row["pnr_enc"]), f"reservations:{res_id}:pnr"
            )
            item["first_name"] = self.cipher.decrypt_str(
                bytes(row["first_name_enc"]), f"reservations:{res_id}:first_name"
            )
            item["last_name"] = self.cipher.decrypt_str(
                bytes(row["last_name_enc"]), f"reservations:{res_id}:last_name"
            )
        return item

    def _insert_reservation_locked(
        self,
        trip_id: str,
        confirmation_number: str,
        first_name: str,
        last_name: str,
        now: float,
    ) -> dict[str, Any]:
        pnr = confirmation_number.strip().upper()
        first = first_name.strip().upper()
        last = last_name.strip().upper()
        if not pnr:
            raise ValueError("confirmation_number cannot be empty.")
        if not first or not last:
            raise ValueError("first_name and last_name cannot be empty.")

        res_id = uuid.uuid4().hex
        pnr_enc = self.cipher.encrypt_str(pnr, f"reservations:{res_id}:pnr")
        first_enc = self.cipher.encrypt_str(first, f"reservations:{res_id}:first_name")
        last_enc = self.cipher.encrypt_str(last, f"reservations:{res_id}:last_name")
        pnr_masked = mask_pnr(pnr)
        name_masked = mask_name(first, last)

        self._conn.execute(
            """
            INSERT INTO reservations (
                id, trip_id, pnr_enc, pnr_masked,
                first_name_enc, last_name_enc, name_masked,
                status, last_message, boarding_passes_enc, checked_in_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'IDLE', NULL, NULL, NULL, ?)
            """,
            (
                res_id,
                trip_id,
                sqlite3.Binary(pnr_enc),
                pnr_masked,
                sqlite3.Binary(first_enc),
                sqlite3.Binary(last_enc),
                name_masked,
                now,
            ),
        )

        redactor = get_redactor()
        redactor.register_pnr(pnr)
        redactor.register_name(first, last)

        return {
            "id": res_id,
            "trip_id": trip_id,
            "pnr_masked": pnr_masked,
            "name_masked": name_masked,
            "status": "IDLE",
            "last_message": None,
            "boarding_passes": [],
            "checked_in_at": None,
            "created_at": now,
        }

    def _assemble_trip_locked(
        self, trip_row: sqlite3.Row, include_decrypted_pnr: bool
    ) -> dict[str, Any]:
        res_rows = self._conn.execute(
            "SELECT * FROM reservations WHERE trip_id = ? ORDER BY created_at ASC, id ASC",
            (trip_row["id"],),
        ).fetchall()
        return {
            "id": trip_row["id"],
            "label": trip_row["label"],
            "checkin_time_str": trip_row["checkin_time_str"],
            "timezone": trip_row["timezone"],
            "target_epoch": trip_row["target_epoch"],
            "engine_type": trip_row["engine_type"],
            "lead_time_seconds": trip_row["lead_time_seconds"],
            "poll_interval_seconds": trip_row["poll_interval_seconds"],
            "max_poll_seconds": trip_row["max_poll_seconds"],
            "status": trip_row["status"],
            "is_dry_run": bool(trip_row["is_dry_run"]),
            "created_at": trip_row["created_at"],
            "updated_at": trip_row["updated_at"],
            "completed_at": trip_row["completed_at"],
            "purge_after": trip_row["purge_after"],
            "reservations": [
                self._deserialize_reservation(r, include_decrypted_pnr)
                for r in res_rows
            ],
        }

    # ------------------------------------------------------------------
    # Trips & Reservations
    # ------------------------------------------------------------------

    def create_trip(
        self,
        label: str,
        checkin_time_str: str,
        timezone: str,
        target_epoch: float,
        engine_type: str,
        lead_time_seconds: float,
        poll_interval_seconds: float,
        max_poll_seconds: float,
        reservations_input: list[dict[str, Any]],
        is_dry_run: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        trip_id = uuid.uuid4().hex
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO trips (
                    id, label, checkin_time_str, timezone, target_epoch,
                    engine_type, lead_time_seconds, poll_interval_seconds,
                    max_poll_seconds, status, is_dry_run, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'SCHEDULED', ?, ?, ?)
                """,
                (
                    trip_id,
                    label.strip(),
                    checkin_time_str.strip(),
                    timezone.strip(),
                    float(target_epoch),
                    engine_type.strip(),
                    float(lead_time_seconds),
                    float(poll_interval_seconds),
                    float(max_poll_seconds),
                    1 if is_dry_run else 0,
                    now,
                    now,
                ),
            )
            for item in reservations_input:
                self._insert_reservation_locked(
                    trip_id=trip_id,
                    confirmation_number=str(item["confirmation_number"]),
                    first_name=str(item["first_name"]),
                    last_name=str(item["last_name"]),
                    now=now,
                )
            self._conn.commit()
            trip = self.get_trip(trip_id, include_decrypted_pnr=False)
            assert trip is not None
            return trip

    def list_trips(self, include_decrypted_pnr: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM trips ORDER BY target_epoch ASC, created_at ASC"
            ).fetchall()
            return [
                self._assemble_trip_locked(row, include_decrypted_pnr) for row in rows
            ]

    def get_trip(
        self, trip_id: str, include_decrypted_pnr: bool = False
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM trips WHERE id = ?", (trip_id,)
            ).fetchone()
            if row is None:
                return None
            return self._assemble_trip_locked(row, include_decrypted_pnr)

    def update_trip(self, trip_id: str, **fields: Any) -> Optional[dict[str, Any]]:
        filtered = {
            k: v for k, v in fields.items() if k in _ALLOWED_TRIP_UPDATE_FIELDS
        }
        with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM trips WHERE id = ?", (trip_id,)
            ).fetchone()
            if existing is None:
                return None

            if filtered:
                if "is_dry_run" in filtered:
                    filtered["is_dry_run"] = 1 if filtered["is_dry_run"] else 0
                filtered["updated_at"] = time.time()
                assignments = ", ".join(f"{col} = ?" for col in filtered.keys())
                values = list(filtered.values()) + [trip_id]
                self._conn.execute(
                    f"UPDATE trips SET {assignments} WHERE id = ?",
                    values,
                )
                self._conn.commit()
            return self.get_trip(trip_id, include_decrypted_pnr=False)

    def update_trip_status(
        self,
        trip_id: str,
        status: str,
        completed_at: Optional[float] = None,
        purge_after: Optional[float] = None,
    ) -> None:
        now = time.time()
        with self._lock:
            clauses = ["status = ?", "updated_at = ?"]
            params: list[Any] = [status, now]
            if completed_at is not None:
                clauses.append("completed_at = ?")
                params.append(float(completed_at))
            if purge_after is not None:
                clauses.append("purge_after = ?")
                params.append(float(purge_after))
            params.append(trip_id)
            self._conn.execute(
                f"UPDATE trips SET {', '.join(clauses)} WHERE id = ?",
                params,
            )
            self._conn.commit()

    def delete_trip(
        self, trip_id: str, screenshot_dir: Optional[Path] = None
    ) -> bool:
        with self._lock:
            file_names: list[str] = []
            if screenshot_dir is not None:
                rows = self._conn.execute(
                    "SELECT file_name FROM screenshots WHERE trip_id = ?", (trip_id,)
                ).fetchall()
                file_names = [row["file_name"] for row in rows]

            cur = self._conn.execute("DELETE FROM trips WHERE id = ?", (trip_id,))
            self._conn.commit()
            deleted = cur.rowcount > 0

        if deleted and screenshot_dir is not None:
            base = Path(screenshot_dir).resolve()
            for fname in file_names:
                try:
                    target = (base / fname).resolve()
                    if target.parent == base and target.exists():
                        target.unlink()
                except OSError:
                    pass
        return deleted

    def get_active_trips_for_scheduler(self) -> list[dict[str, Any]]:
        placeholders = ", ".join("?" for _ in _TERMINAL_TRIP_STATUSES)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM trips WHERE status NOT IN ({placeholders}) "
                "ORDER BY target_epoch ASC, created_at ASC",
                _TERMINAL_TRIP_STATUSES,
            ).fetchall()
            return [
                self._assemble_trip_locked(row, include_decrypted_pnr=True)
                for row in rows
            ]

    def reveal_reservation_pnr(
        self, trip_id: str, res_id: str
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM reservations WHERE id = ? AND trip_id = ?",
                (res_id, trip_id),
            ).fetchone()
            if row is None:
                return None
            return {
                "id": res_id,
                "trip_id": trip_id,
                "confirmation_number": self.cipher.decrypt_str(
                    bytes(row["pnr_enc"]), f"reservations:{res_id}:pnr"
                ),
                "first_name": self.cipher.decrypt_str(
                    bytes(row["first_name_enc"]), f"reservations:{res_id}:first_name"
                ),
                "last_name": self.cipher.decrypt_str(
                    bytes(row["last_name_enc"]), f"reservations:{res_id}:last_name"
                ),
                "pnr_masked": row["pnr_masked"],
                "name_masked": row["name_masked"],
            }

    def add_reservation_to_trip(
        self,
        trip_id: str,
        confirmation_number: str,
        first_name: str,
        last_name: str,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            exists = self._conn.execute(
                "SELECT id FROM trips WHERE id = ?", (trip_id,)
            ).fetchone()
            if exists is None:
                raise KeyError(f"Trip '{trip_id}' not found.")
            res = self._insert_reservation_locked(
                trip_id=trip_id,
                confirmation_number=confirmation_number,
                first_name=first_name,
                last_name=last_name,
                now=now,
            )
            self._conn.execute(
                "UPDATE trips SET updated_at = ? WHERE id = ?", (now, trip_id)
            )
            self._conn.commit()
            return res

    def delete_reservation(self, trip_id: str, res_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM reservations WHERE id = ? AND trip_id = ?",
                (res_id, trip_id),
            )
            if cur.rowcount > 0:
                self._conn.execute(
                    "UPDATE trips SET updated_at = ? WHERE id = ?",
                    (time.time(), trip_id),
                )
            self._conn.commit()
            return cur.rowcount > 0

    def update_reservation_result(
        self,
        res_id: str,
        status: str,
        last_message: Optional[str],
        boarding_passes: list[dict[str, Any]],
        checked_in_at: Optional[float],
    ) -> None:
        redacted_msg = (
            get_redactor().redact(last_message)
            if isinstance(last_message, str)
            else None
        )
        normalized_bps = [_normalize_boarding_pass(bp) for bp in (boarding_passes or [])]
        bp_enc = (
            sqlite3.Binary(
                self.cipher.encrypt_str(
                    json.dumps(normalized_bps),
                    f"reservations:{res_id}:boarding_passes",
                )
            )
            if normalized_bps
            else None
        )
        with self._lock:
            self._conn.execute(
                """
                UPDATE reservations
                SET status = ?, last_message = ?, boarding_passes_enc = ?, checked_in_at = ?
                WHERE id = ?
                """,
                (status, redacted_msg, bp_enc, checked_in_at, res_id),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def create_session(
        self,
        ip: str,
        user_agent: str,
        idle_seconds: int,
        max_seconds: int,
    ) -> tuple[str, str]:
        raw_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        token_hash = _sha256_hex(raw_token)
        now = time.time()
        idle_expires_at = now + idle_seconds
        max_expires_at = now + max_seconds
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sessions (
                    token_hash, csrf_token, ip, user_agent,
                    created_at, last_seen_at, idle_expires_at, max_expires_at, idle_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    token_hash,
                    csrf_token,
                    ip or "",
                    (user_agent or "")[:512],
                    now,
                    now,
                    idle_expires_at,
                    max_expires_at,
                    int(idle_seconds),
                ),
            )
            self._conn.commit()
        return raw_token, csrf_token

    def get_session_by_token(self, raw_token: str) -> Optional[dict[str, Any]]:
        if not raw_token:
            return None
        token_hash = _sha256_hex(raw_token)
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            if row is None:
                return None

            if now > row["idle_expires_at"] or now > row["max_expires_at"]:
                self._conn.execute(
                    "DELETE FROM sessions WHERE token_hash = ?", (token_hash,)
                )
                self._conn.commit()
                return None

            new_idle = min(now + row["idle_seconds"], row["max_expires_at"])
            self._conn.execute(
                "UPDATE sessions SET last_seen_at = ?, idle_expires_at = ? WHERE token_hash = ?",
                (now, new_idle, token_hash),
            )
            self._conn.commit()
            return {
                "token_hash": row["token_hash"],
                "csrf_token": row["csrf_token"],
                "ip": row["ip"],
                "user_agent": row["user_agent"],
                "created_at": row["created_at"],
                "last_seen_at": now,
                "idle_expires_at": new_idle,
                "max_expires_at": row["max_expires_at"],
            }

    def delete_session(self, raw_token: str) -> None:
        if not raw_token:
            return
        token_hash = _sha256_hex(raw_token)
        with self._lock:
            self._conn.execute(
                "DELETE FROM sessions WHERE token_hash = ?", (token_hash,)
            )
            self._conn.commit()

    def delete_all_sessions(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM sessions")
            self._conn.commit()
            return int(cur.rowcount)

    # ------------------------------------------------------------------
    # Authentication Lockouts & Flood Throttling
    # ------------------------------------------------------------------

    def check_lockout(self, key: str) -> tuple[bool, int]:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT locked_until FROM auth_lockouts WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return False, 0
            remaining = row["locked_until"] - now
            if remaining > 0:
                return True, int(math.ceil(remaining))
            return False, 0

    def record_auth_failure(self, key: str) -> tuple[int, int]:
        """Record a failed auth attempt with progressive lockout (5->300s, 10->1800s, 20->86400s)."""
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT failures, locked_until, first_failure_at, last_failure_at "
                "FROM auth_lockouts WHERE key = ?",
                (key,),
            ).fetchone()

            if row is None or (
                row["locked_until"] <= now and (now - row["last_failure_at"]) > 86400
            ):
                failures = 1
                first_failure_at = now
            else:
                failures = int(row["failures"]) + 1
                first_failure_at = float(row["first_failure_at"])

            lockout_seconds = _progressive_lockout_seconds(failures)
            locked_until = now + lockout_seconds if lockout_seconds > 0 else 0.0

            self._conn.execute(
                """
                INSERT INTO auth_lockouts (key, failures, locked_until, first_failure_at, last_failure_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    failures = excluded.failures,
                    locked_until = excluded.locked_until,
                    first_failure_at = excluded.first_failure_at,
                    last_failure_at = excluded.last_failure_at
                """,
                (key, failures, locked_until, first_failure_at, now),
            )
            self._conn.commit()
            return failures, lockout_seconds

    def record_flood_failure(
        self,
        key: str,
        window_seconds: int = 300,
        threshold: int = 30,
        lockout_seconds: int = 300,
    ) -> tuple[int, int]:
        """Track failures within a rolling window (used for global brute-force flood throttle)."""
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT failures, locked_until, first_failure_at, last_failure_at "
                "FROM auth_lockouts WHERE key = ?",
                (key,),
            ).fetchone()

            if row is None or (
                row["locked_until"] <= now
                and (now - row["first_failure_at"]) > window_seconds
            ):
                failures = 1
                first_failure_at = now
            else:
                failures = int(row["failures"]) + 1
                first_failure_at = float(row["first_failure_at"])

            applied_lockout = lockout_seconds if failures >= threshold else 0
            locked_until = now + applied_lockout if applied_lockout > 0 else 0.0

            self._conn.execute(
                """
                INSERT INTO auth_lockouts (key, failures, locked_until, first_failure_at, last_failure_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    failures = excluded.failures,
                    locked_until = excluded.locked_until,
                    first_failure_at = excluded.first_failure_at,
                    last_failure_at = excluded.last_failure_at
                """,
                (key, failures, locked_until, first_failure_at, now),
            )
            self._conn.commit()
            return failures, applied_lockout

    def reset_auth_failures(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM auth_lockouts WHERE key = ?", (key,))
            self._conn.commit()

    # ------------------------------------------------------------------
    # VAPID Keys & Web Push Subscriptions
    # ------------------------------------------------------------------

    def get_or_create_vapid_keys(self) -> tuple[str, str]:
        """Return (public_b64url, private_pem), generating and persisting encrypted P-256 keys once."""
        with self._lock:
            pub_row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'vapid_public_key'"
            ).fetchone()
            priv_row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'vapid_private_key_enc'"
            ).fetchone()

            if pub_row is not None and priv_row is not None:
                public_b64url = bytes(pub_row["value"]).decode("ascii")
                private_pem = self.cipher.decrypt_str(
                    bytes(priv_row["value"]), "meta:vapid_private_key"
                )
                return public_b64url, private_pem

            private_key = ec.generate_private_key(ec.SECP256R1())
            private_pem = private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            ).decode("ascii")
            public_uncompressed = private_key.public_key().public_bytes(
                encoding=serialization.Encoding.X962,
                format=serialization.PublicFormat.UncompressedPoint,
            )
            public_b64url = (
                base64.urlsafe_b64encode(public_uncompressed)
                .rstrip(b"=")
                .decode("ascii")
            )

            priv_enc = self.cipher.encrypt_str(private_pem, "meta:vapid_private_key")
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('vapid_public_key', ?)",
                (sqlite3.Binary(public_b64url.encode("ascii")),),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('vapid_private_key_enc', ?)",
                (sqlite3.Binary(priv_enc),),
            )
            self._conn.commit()
            get_redactor().register_secret(private_pem)
            return public_b64url, private_pem

    def upsert_push_subscription(
        self,
        endpoint: str,
        p256dh: str,
        auth: str,
        user_agent: str,
    ) -> str:
        if not endpoint or not p256dh or not auth:
            raise ValueError("Push subscription requires endpoint, p256dh, and auth.")
        endpoint_hash = _sha256_hex(endpoint)
        now = time.time()
        with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM push_subscriptions WHERE endpoint_hash = ?",
                (endpoint_hash,),
            ).fetchone()
            sub_id = existing["id"] if existing is not None else uuid.uuid4().hex

            endpoint_enc = self.cipher.encrypt_str(
                endpoint, f"push_subscriptions:{sub_id}:endpoint"
            )
            p256dh_enc = self.cipher.encrypt_str(
                p256dh, f"push_subscriptions:{sub_id}:p256dh"
            )
            auth_enc = self.cipher.encrypt_str(
                auth, f"push_subscriptions:{sub_id}:auth"
            )

            if existing is not None:
                self._conn.execute(
                    """
                    UPDATE push_subscriptions
                    SET endpoint_enc = ?, p256dh_enc = ?, auth_enc = ?,
                        user_agent = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        sqlite3.Binary(endpoint_enc),
                        sqlite3.Binary(p256dh_enc),
                        sqlite3.Binary(auth_enc),
                        (user_agent or "")[:512],
                        now,
                        sub_id,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO push_subscriptions (
                        id, endpoint_hash, endpoint_enc, p256dh_enc, auth_enc,
                        user_agent, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sub_id,
                        endpoint_hash,
                        sqlite3.Binary(endpoint_enc),
                        sqlite3.Binary(p256dh_enc),
                        sqlite3.Binary(auth_enc),
                        (user_agent or "")[:512],
                        now,
                        now,
                    ),
                )
            self._conn.commit()
            return sub_id

    def delete_push_subscription(self, endpoint: str) -> bool:
        if not endpoint:
            return False
        endpoint_hash = _sha256_hex(endpoint)
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM push_subscriptions WHERE endpoint_hash = ?",
                (endpoint_hash,),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_push_subscriptions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM push_subscriptions ORDER BY created_at ASC"
            ).fetchall()
            subs: list[dict[str, Any]] = []
            for row in rows:
                sub_id = row["id"]
                subs.append(
                    {
                        "id": sub_id,
                        "endpoint": self.cipher.decrypt_str(
                            bytes(row["endpoint_enc"]),
                            f"push_subscriptions:{sub_id}:endpoint",
                        ),
                        "p256dh": self.cipher.decrypt_str(
                            bytes(row["p256dh_enc"]),
                            f"push_subscriptions:{sub_id}:p256dh",
                        ),
                        "auth": self.cipher.decrypt_str(
                            bytes(row["auth_enc"]),
                            f"push_subscriptions:{sub_id}:auth",
                        ),
                        "user_agent": row["user_agent"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                )
            return subs

    # ------------------------------------------------------------------
    # Runtime App Settings
    # ------------------------------------------------------------------

    def get_app_settings(self) -> dict[str, Any]:
        result = dict(DEFAULT_APP_SETTINGS)
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM app_settings").fetchall()
            for row in rows:
                key = row["key"]
                if key in _ALLOWED_APP_SETTING_KEYS:
                    try:
                        result[key] = json.loads(row["value"])
                    except json.JSONDecodeError:
                        result[key] = row["value"]
        return result

    def update_app_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            for key, value in updates.items():
                if key not in _ALLOWED_APP_SETTING_KEYS:
                    continue
                self._conn.execute(
                    "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
                    (key, json.dumps(value)),
                )
            self._conn.commit()
        return self.get_app_settings()

    # ------------------------------------------------------------------
    # Encrypted Debug Screenshots
    # ------------------------------------------------------------------

    def save_encrypted_screenshot(
        self,
        trip_id: str,
        res_id: str,
        png_bytes: bytes,
        label: str,
        screenshot_dir: Path,
    ) -> str:
        target_dir = Path(screenshot_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        screenshot_id = uuid.uuid4().hex
        file_name = f"{screenshot_id}.enc"
        file_path = target_dir / file_name

        encrypted = self.cipher.encrypt_bytes(
            png_bytes, f"screenshots:{screenshot_id}:png"
        )
        file_path.write_bytes(encrypted)
        _chmod_0600(file_path)

        safe_label = get_redactor().redact((label or "debug").strip())[:120]
        now = time.time()
        expires_at = now + 86400.0  # 24-hour TTL for encrypted debug screenshots

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO screenshots (
                    id, trip_id, reservation_id, label, file_name, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (screenshot_id, trip_id, res_id, safe_label, file_name, now, expires_at),
            )
            self._conn.commit()
        return screenshot_id

    def get_encrypted_screenshot(
        self, screenshot_id: str, screenshot_dir: Path
    ) -> Optional[bytes]:
        with self._lock:
            row = self._conn.execute(
                "SELECT file_name FROM screenshots WHERE id = ?", (screenshot_id,)
            ).fetchone()
            if row is None:
                return None
            file_name = row["file_name"]

        base = Path(screenshot_dir).resolve()
        target = (base / file_name).resolve()
        if target.parent != base or not target.exists():
            return None

        encrypted = target.read_bytes()
        return self.cipher.decrypt_bytes(encrypted, f"screenshots:{screenshot_id}:png")

    def list_screenshots_for_trip(self, trip_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, trip_id, reservation_id, label, created_at, expires_at
                FROM screenshots
                WHERE trip_id = ?
                ORDER BY created_at DESC
                """,
                (trip_id,),
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "trip_id": row["trip_id"],
                    "reservation_id": row["reservation_id"],
                    "label": row["label"],
                    "created_at": row["created_at"],
                    "expires_at": row["expires_at"],
                }
                for row in rows
            ]

    # ------------------------------------------------------------------
    # Retention & Auto-Purge
    # ------------------------------------------------------------------

    def purge_expired_data(
        self, now_ts: float, screenshot_dir: Path
    ) -> dict[str, int]:
        """Purge expired trips, screenshots (DB + .enc files), sessions, and stale lockouts."""
        base = Path(screenshot_dir).resolve()
        files_to_delete: set[str] = set()

        with self._lock:
            # 1. Expired screenshots (>24h TTL)
            exp_ss_rows = self._conn.execute(
                "SELECT id, file_name FROM screenshots WHERE expires_at <= ?",
                (now_ts,),
            ).fetchall()
            for row in exp_ss_rows:
                files_to_delete.add(row["file_name"])
            ss_cur = self._conn.execute(
                "DELETE FROM screenshots WHERE expires_at <= ?",
                (now_ts,),
            )
            screenshots_purged = int(ss_cur.rowcount)

            # 2. Expired trips (and collect any remaining screenshots for those trips)
            exp_trip_ss_rows = self._conn.execute(
                """
                SELECT s.file_name
                FROM screenshots s
                JOIN trips t ON s.trip_id = t.id
                WHERE t.purge_after IS NOT NULL AND t.purge_after <= ?
                """,
                (now_ts,),
            ).fetchall()
            for row in exp_trip_ss_rows:
                files_to_delete.add(row["file_name"])
                screenshots_purged += 1

            trip_cur = self._conn.execute(
                "DELETE FROM trips WHERE purge_after IS NOT NULL AND purge_after <= ?",
                (now_ts,),
            )
            trips_purged = int(trip_cur.rowcount)

            # 3. Expired sessions
            sess_cur = self._conn.execute(
                "DELETE FROM sessions WHERE idle_expires_at <= ? OR max_expires_at <= ?",
                (now_ts, now_ts),
            )
            sessions_purged = int(sess_cur.rowcount)

            # 4. Expired lockouts (unlocked and >24h old)
            lock_cur = self._conn.execute(
                "DELETE FROM auth_lockouts WHERE locked_until <= ? AND last_failure_at <= ?",
                (now_ts, now_ts - 86400.0),
            )
            lockouts_purged = int(lock_cur.rowcount)

            # Collect remaining valid screenshot filenames so orphan .enc files are also purged.
            live_ss_rows = self._conn.execute(
                "SELECT file_name FROM screenshots"
            ).fetchall()
            live_file_names = {row["file_name"] for row in live_ss_rows}

            self._conn.commit()
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.Error:
                pass

        # Remove expired and orphaned .enc files on disk outside the DB lock
        if base.exists():
            for fname in files_to_delete:
                try:
                    target = (base / fname).resolve()
                    if target.parent == base and target.exists():
                        target.unlink()
                except OSError:
                    pass
            for enc_file in base.glob("*.enc"):
                if enc_file.name not in live_file_names:
                    try:
                        enc_file.unlink()
                    except OSError:
                        pass

        return {
            "trips_purged": trips_purged,
            "screenshots_purged": screenshots_purged,
            "sessions_purged": sessions_purged,
            "lockouts_purged": lockouts_purged,
        }
