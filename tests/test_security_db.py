"""Security, cryptography, encrypted SQLite storage, redaction, and secret-init tests."""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import pywebpush
from cryptography.exceptions import InvalidTag

from app.auth import hash_password, verify_password
from app.config import Settings, load_settings
from app.crypto import FieldCipher, derive_key, mask_name, mask_pnr
from app.database import EncryptedDatabase
from app.push import WebPushService
from app.redaction import RedactingFilter, SensitiveRedactor, get_redactor

STRONG_ENC_PW = "Correct-Horse-Battery-Staple-2026!"
WRONG_ENC_PW = "Wrong-Horse-Battery-Staple-2026!"


def _read_all_db_bytes(db_path: Path) -> bytes:
    """Read raw bytes from SQLite main file, WAL, and SHM files."""
    chunks = []
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if candidate.exists():
            chunks.append(candidate.read_bytes())
    return b"".join(chunks)


def test_field_cipher_roundtrip_tamper_and_aad_mismatch():
    salt = os.urandom(16)
    key = derive_key(STRONG_ENC_PW, salt)
    assert len(key) == 32

    cipher = FieldCipher(key)
    ct1 = cipher.encrypt_str("AB12C7", aad="reservations:r1:pnr")
    ct2 = cipher.encrypt_str("AB12C7", aad="reservations:r1:pnr")

    # Random nonce ensures ciphertext non-determinism
    assert ct1 != ct2
    assert cipher.decrypt_str(ct1, aad="reservations:r1:pnr") == "AB12C7"
    assert cipher.decrypt_str(ct2, aad="reservations:r1:pnr") == "AB12C7"

    # AAD mismatch must fail authentication
    with pytest.raises(InvalidTag):
        cipher.decrypt_str(ct1, aad="reservations:r2:pnr")
    with pytest.raises(InvalidTag):
        cipher.decrypt_str(ct1, aad="reservations:r1:first_name")

    # Single bit flip in ciphertext or tag must fail authentication
    tampered = bytearray(ct1)
    tampered[-1] ^= 0x01
    with pytest.raises(InvalidTag):
        cipher.decrypt_str(bytes(tampered), aad="reservations:r1:pnr")

    tampered_nonce = bytearray(ct1)
    tampered_nonce[0] ^= 0x80
    with pytest.raises(InvalidTag):
        cipher.decrypt_str(bytes(tampered_nonce), aad="reservations:r1:pnr")

    # Sentinel verification
    sentinel = cipher.make_sentinel()
    assert cipher.verify_sentinel(sentinel) is True
    other_cipher = FieldCipher(derive_key(WRONG_ENC_PW, salt))
    assert other_cipher.verify_sentinel(sentinel) is False


def test_aes_gcm_encryption_at_rest_no_plaintext_on_disk(tmp_path: Path):
    db_path = tmp_path / "swa.db"
    db = EncryptedDatabase(db_path, STRONG_ENC_PW)

    trip = db.create_trip(
        label="Denver Ski Weekend",
        checkin_time_str="2026-12-30 14:00:00",
        timezone="America/Chicago",
        target_epoch=time.time() + 3600,
        engine_type="browser",
        lead_time_seconds=0.0,
        poll_interval_seconds=0.5,
        max_poll_seconds=30.0,
        reservations_input=[
            {
                "confirmation_number": "XK94QT",
                "first_name": "Eleanor",
                "last_name": "Vancewood",
            }
        ],
    )
    res_id = trip["reservations"][0]["id"]
    db.update_reservation_result(
        res_id=res_id,
        status="SUCCESS",
        last_message="Checked in Eleanor Vancewood PNR XK94QT -> A19",
        boarding_passes=[
            {
                "passenger_name": "ELEANOR VANCEWOOD",
                "boarding_group": "A",
                "boarding_position": "19",
                "flight_number": "WN1234",
            }
        ],
        checked_in_at=time.time(),
    )
    raw_session_token, _ = db.create_session("127.0.0.1", "TestAgent/1.0", 3600, 86400)
    pub_key, priv_pem = db.get_or_create_vapid_keys()
    assert pub_key and "BEGIN PRIVATE KEY" in priv_pem

    secret_endpoint = "https://fcm.googleapis.com/fcm/send/super-secret-endpoint-token-999"
    secret_p256dh = "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM"
    secret_auth = "tBHItJI5svbpez7KI4CCXg"
    db.upsert_push_subscription(secret_endpoint, secret_p256dh, secret_auth, "Chrome/130")

    # Force WAL checkpoint so all data is flushed into main DB file too
    db._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    db.close()

    # Verify DB file permissions are 0600
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    # Raw bytes on disk must NEVER contain any plaintext PII, secrets, or tokens
    raw_bytes = _read_all_db_bytes(db_path)
    raw_lower = raw_bytes.lower()
    forbidden = [
        b"xk94qt",
        b"eleanor",
        b"vancewood",
        b"super-secret-endpoint-token-999",
        secret_p256dh.lower().encode(),
        secret_auth.lower().encode(),
        raw_session_token.lower().encode(),
        b"begin private key",
        STRONG_ENC_PW.lower().encode(),
    ]
    for needle in forbidden:
        assert needle not in raw_lower, f"Plaintext sensitive value leaked in SQLite bytes: {needle!r}"

    # Verify reopening with the right password decrypts properly
    db2 = EncryptedDatabase(db_path, STRONG_ENC_PW)
    try:
        revealed = db2.reveal_reservation_pnr(trip["id"], res_id)
        assert revealed is not None
        assert revealed["confirmation_number"] == "XK94QT"
        assert revealed["first_name"] == "ELEANOR"
        assert revealed["last_name"] == "VANCEWOOD"

        # Default list_trips masks PII
        listed = db2.list_trips(include_decrypted_pnr=False)
        assert listed[0]["reservations"][0]["pnr_masked"] == "XK***T"
        assert listed[0]["reservations"][0]["name_masked"] == "E*** V***"
        assert "confirmation_number" not in listed[0]["reservations"][0]
        assert "XK94QT" not in (listed[0]["reservations"][0]["last_message"] or "")
        assert "Vancewood" not in (listed[0]["reservations"][0]["last_message"] or "")
    finally:
        db2.close()


def test_wrong_encryption_password_fails_fast_on_startup(tmp_path: Path):
    db_path = tmp_path / "vault.db"
    db = EncryptedDatabase(db_path, STRONG_ENC_PW)
    db.close()

    with pytest.raises(ValueError, match="DATA_ENCRYPTION_PASSWORD"):
        EncryptedDatabase(db_path, WRONG_ENC_PW)


def test_db_ciphertext_tampering_and_row_swap_fail_decryption(tmp_path: Path):
    db_path = tmp_path / "tamper.db"
    db = EncryptedDatabase(db_path, STRONG_ENC_PW)
    trip = db.create_trip(
        label="Swap Test",
        checkin_time_str="2026-12-30 14:00:00",
        timezone="America/Chicago",
        target_epoch=time.time() + 3600,
        engine_type="mock",
        lead_time_seconds=0.0,
        poll_interval_seconds=0.5,
        max_poll_seconds=10.0,
        reservations_input=[
            {"confirmation_number": "AAA111", "first_name": "Alice", "last_name": "Alpha"},
            {"confirmation_number": "BBB222", "first_name": "Bob", "last_name": "Beta"},
        ],
    )
    res1_id = trip["reservations"][0]["id"]
    res2_id = trip["reservations"][1]["id"]
    db.close()

    # Cross-row ciphertext swap (AAD binds row ID, so swapping pnr_enc between rows MUST fail!)
    raw_conn = sqlite3.connect(str(db_path))
    row1 = raw_conn.execute("SELECT pnr_enc FROM reservations WHERE id = ?", (res1_id,)).fetchone()[0]
    row2 = raw_conn.execute("SELECT pnr_enc FROM reservations WHERE id = ?", (res2_id,)).fetchone()[0]
    raw_conn.execute("UPDATE reservations SET pnr_enc = ? WHERE id = ?", (row2, res1_id))
    raw_conn.commit()
    raw_conn.close()

    # Opening DB attempts to register existing PII in redactor and immediately catches AAD tamper!
    with pytest.raises(InvalidTag):
        EncryptedDatabase(db_path, STRONG_ENC_PW)

    # Restore row1 and instead tamper with 1 byte in row2
    raw_conn = sqlite3.connect(str(db_path))
    raw_conn.execute("UPDATE reservations SET pnr_enc = ? WHERE id = ?", (row1, res1_id))
    corrupted = bytearray(row2)
    corrupted[-2] ^= 0xFF
    raw_conn.execute("UPDATE reservations SET pnr_enc = ? WHERE id = ?", (bytes(corrupted), res2_id))
    raw_conn.commit()
    raw_conn.close()

    with pytest.raises(InvalidTag):
        EncryptedDatabase(db_path, STRONG_ENC_PW)


def test_seven_day_auto_purge_and_24h_screenshot_purge(tmp_path: Path):
    db_path = tmp_path / "purge.db"
    ss_dir = tmp_path / "screenshots"
    db = EncryptedDatabase(db_path, STRONG_ENC_PW)

    now = time.time()
    # 1. Expired trip (>7 days old) + reservation + screenshot
    expired_trip = db.create_trip(
        label="Old Trip",
        checkin_time_str="2026-12-01 10:00:00",
        timezone="America/Chicago",
        target_epoch=now - 8 * 86400,
        engine_type="mock",
        lead_time_seconds=0.0,
        poll_interval_seconds=0.5,
        max_poll_seconds=10.0,
        reservations_input=[
            {"confirmation_number": "OLD999", "first_name": "Old", "last_name": "Traveler"}
        ],
    )
    db.update_trip_status(
        expired_trip["id"],
        "COMPLETED",
        completed_at=now - 8 * 86400,
        purge_after=now - 86400,  # expired 1 day ago
    )
    old_trip_ss_id = db.save_encrypted_screenshot(
        expired_trip["id"],
        expired_trip["reservations"][0]["id"],
        b"\x89PNG\r\n\x1a\nold-trip-shot",
        "old_trip_shot",
        ss_dir,
    )

    # 2. Active trip with an expired (>24h) screenshot and a fresh screenshot
    active_trip = db.create_trip(
        label="Active Trip",
        checkin_time_str="2026-12-30 10:00:00",
        timezone="America/Chicago",
        target_epoch=now + 86400,
        engine_type="mock",
        lead_time_seconds=0.0,
        poll_interval_seconds=0.5,
        max_poll_seconds=10.0,
        reservations_input=[
            {"confirmation_number": "ACT777", "first_name": "Active", "last_name": "Flyer"}
        ],
    )
    active_res_id = active_trip["reservations"][0]["id"]
    stale_ss_id = db.save_encrypted_screenshot(
        active_trip["id"], active_res_id, b"\x89PNG\r\n\x1a\nstale", "stale_shot", ss_dir
    )
    fresh_ss_id = db.save_encrypted_screenshot(
        active_trip["id"], active_res_id, b"\x89PNG\r\n\x1a\nfresh", "fresh_shot", ss_dir
    )
    # Age stale screenshot past 24h
    db._conn.execute(
        "UPDATE screenshots SET expires_at = ? WHERE id = ?",
        (now - 60.0, stale_ss_id),
    )

    # Create orphan .enc file
    orphan_enc = ss_dir / "orphan-file.enc"
    orphan_enc.write_bytes(b"orphaned-ciphertext")

    # 3. Expired session & active session
    expired_token, _ = db.create_session("10.0.0.1", "OldUA", 60, 120)
    active_token, _ = db.create_session("10.0.0.2", "ActiveUA", 3600, 86400)
    db._conn.execute(
        "UPDATE sessions SET idle_expires_at = ?, max_expires_at = ? WHERE ip = '10.0.0.1'",
        (now - 10, now - 10),
    )

    # 4. Stale lockout (>24h old & unlocked) & active lockout
    db.record_auth_failure("ip:192.0.2.10")
    db.record_auth_failure("ip:192.0.2.20")
    db._conn.execute(
        "UPDATE auth_lockouts SET locked_until = ?, last_failure_at = ? WHERE key = 'ip:192.0.2.10'",
        (now - 1000, now - 90000),
    )
    db._conn.commit()

    summary = db.purge_expired_data(now, ss_dir)
    assert summary["trips_purged"] == 1
    assert summary["screenshots_purged"] == 2  # stale_ss + old_trip_ss
    assert summary["sessions_purged"] == 1
    assert summary["lockouts_purged"] == 1

    # Expired trip and its reservations are gone
    assert db.get_trip(expired_trip["id"]) is None
    res_count = db._conn.execute(
        "SELECT COUNT(*) FROM reservations WHERE trip_id = ?", (expired_trip["id"],)
    ).fetchone()[0]
    assert res_count == 0

    # Active trip remains intact
    assert db.get_trip(active_trip["id"]) is not None

    # Expired/orphan .enc files deleted; fresh screenshot intact & decryptable
    assert not (ss_dir / f"{old_trip_ss_id}.enc").exists()
    assert not (ss_dir / f"{stale_ss_id}.enc").exists()
    assert not orphan_enc.exists()
    assert (ss_dir / f"{fresh_ss_id}.enc").exists()
    assert db.get_encrypted_screenshot(stale_ss_id, ss_dir) is None
    assert db.get_encrypted_screenshot(fresh_ss_id, ss_dir) == b"\x89PNG\r\n\x1a\nfresh"

    # Expired session gone, active session valid
    assert db.get_session_by_token(expired_token) is None
    assert db.get_session_by_token(active_token) is not None

    # Stale lockout gone, recent lockout kept
    stale_lock = db._conn.execute(
        "SELECT * FROM auth_lockouts WHERE key = 'ip:192.0.2.10'"
    ).fetchone()
    fresh_lock = db._conn.execute(
        "SELECT * FROM auth_lockouts WHERE key = 'ip:192.0.2.20'"
    ).fetchone()
    assert stale_lock is None
    assert fresh_lock is not None
    db.close()


def test_pii_redaction_filter_scrubs_pnrs_names_and_secrets():
    redactor = SensitiveRedactor()
    redactor.register_pnr("Z9X8C7")
    redactor.register_name("Penelope", "Featherington")
    redactor.register_secret("MyUltraSecretEncryptionKey999!")

    logger = logging.getLogger("test.redaction.verifier")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.handlers.clear()

    records: list[str] = []

    class ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    handler = ListHandler()
    handler.addFilter(RedactingFilter(redactor))
    logger.addHandler(handler)

    logger.info("Check-in for %s (%s %s)", "Z9X8C7", "Penelope", "Featherington")
    logger.warning(
        "Raw JSON: confirmationNumber='QW45RT' firstName='Marcus' lastName=\"Sterling\" "
        "DATA_ENCRYPTION_PASSWORD=MyUltraSecretEncryptionKey999! "
        "Authorization: Bearer tok_supersecret_12345 __Host-swa_session=sess_abc123"
    )
    try:
        raise RuntimeError("Failed for Penelope Featherington PNR Z9X8C7")
    except RuntimeError:
        logger.exception("Unhandled error")

    combined = "\n".join(records)
    for leaked in (
        "Z9X8C7",
        "Penelope",
        "Featherington",
        "QW45RT",
        "Marcus",
        "Sterling",
        "MyUltraSecretEncryptionKey999!",
        "tok_supersecret_12345",
        "sess_abc123",
    ):
        assert leaked not in combined, f"Sensitive data leaked in log output: {leaked!r}\n{combined}"

    assert "Z9***7" in combined
    assert "QW***T" in combined
    assert "[REDACTED_NAME]" in combined
    assert "[REDACTED]" in combined


def test_settings_validation_and_non_leaking_repr(tmp_path: Path):
    valid_hash = hash_password("SuperStrongTestPass123!")
    assert verify_password("SuperStrongTestPass123!", valid_hash)
    assert not verify_password("wrong", valid_hash)

    s = load_settings(
        {
            "APP_PASSWORD_HASH": valid_hash,
            "DATA_ENCRYPTION_PASSWORD": STRONG_ENC_PW,
            "DATA_DIR": str(tmp_path),
            "COOKIE_SECURE": "false",
        }
    )
    assert s.db_path == tmp_path / "swa.db"
    assert s.log_dir == tmp_path / "logs"
    assert s.screenshot_dir == tmp_path / "screenshots"
    assert s.cookie_secure is False
    assert STRONG_ENC_PW not in repr(s)
    assert valid_hash not in repr(s)

    # Missing / malformed password hash
    with pytest.raises(ValueError, match="APP_PASSWORD_HASH"):
        load_settings({"APP_PASSWORD_HASH": "not-argon2", "DATA_ENCRYPTION_PASSWORD": STRONG_ENC_PW})

    # Short encryption password (must NOT echo password in exception)
    with pytest.raises(ValueError) as exc_info:
        load_settings({"APP_PASSWORD_HASH": valid_hash, "DATA_ENCRYPTION_PASSWORD": "shortpw123"})
    assert "shortpw123" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_web_push_scrubs_pii_and_removes_410_subscriptions(tmp_path: Path):
    db = EncryptedDatabase(tmp_path / "push.db", STRONG_ENC_PW)
    valid_hash = hash_password("PushTestPassword123!")
    settings = Settings(
        app_password_hash=valid_hash,
        data_encryption_password=STRONG_ENC_PW,
        data_dir=tmp_path,
        cookie_secure=False,
    )
    # Register a PNR & passenger name in DB so redactor knows them
    db.create_trip(
        label="Austin Flight",
        checkin_time_str="2026-12-30 14:00:00",
        timezone="America/Chicago",
        target_epoch=time.time() + 3600,
        engine_type="mock",
        lead_time_seconds=0.0,
        poll_interval_seconds=0.5,
        max_poll_seconds=10.0,
        reservations_input=[
            {"confirmation_number": "PNR88Z", "first_name": "Clarissa", "last_name": "Kensington"}
        ],
    )
    db.upsert_push_subscription("https://push.example/ok", "p256dh_1", "auth_1", "UA1")
    db.upsert_push_subscription("https://push.example/gone", "p256dh_2", "auth_2", "UA2")

    captured_payloads: list[str] = []
    captured_vapid_keys: list = []

    def fake_webpush(subscription_info, data, **kwargs):
        if subscription_info["endpoint"].endswith("/gone"):
            resp = SimpleNamespace(status_code=410)
            raise pywebpush.WebPushException("Gone", response=resp)
        captured_vapid_keys.append(kwargs.get("vapid_private_key"))
        captured_payloads.append(data)

    push_svc = WebPushService(db, settings)
    with patch("app.push.pywebpush.webpush", side_effect=fake_webpush):
        result = await push_svc.send_notification(
            title="Check-in complete for Clarissa Kensington (PNR88Z / UNRG99)",
            body="Boarding position A24 for Clarissa Kensington PNR88Z",
        )

    assert result == {"sent": 1, "failed": 0, "expired_removed": 1, "total": 2}
    assert len(captured_payloads) == 1
    from py_vapid import Vapid01
    assert isinstance(captured_vapid_keys[0], Vapid01)
    headers = captured_vapid_keys[0].sign({"sub": settings.vapid_subject, "aud": "https://fcm.googleapis.com"})
    assert "Authorization" in headers and headers["Authorization"].startswith("vapid ")
    payload = captured_payloads[0]
    assert "A24" in payload
    for secret in ("PNR88Z", "UNRG99", "Clarissa", "Kensington"):
        assert secret not in payload, f"Push payload leaked PII: {secret!r} -> {payload}"

    # 410 subscription must be removed automatically
    remaining = db.list_push_subscriptions()
    assert len(remaining) == 1
    assert remaining[0]["endpoint"] == "https://push.example/ok"
    db.close()


def test_init_secrets_script_non_interactive_and_chmod_600(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("CLOUDFLARE_TUNNEL_TOKEN=existing_tok\n", encoding="utf-8")
    env = dict(os.environ)
    env["TEST_DASH_PW"] = "MySecureDashPass!2026"

    proc = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve().parent.parent / "scripts" / "init_secrets.py"),
            "--non-interactive",
            "--password-env",
            "TEST_DASH_PW",
            "--env-file",
            str(env_file),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "MySecureDashPass!2026" not in proc.stdout
    assert "MySecureDashPass!2026" not in proc.stderr
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    content = env_file.read_text(encoding="utf-8")
    assert "CLOUDFLARE_TUNNEL_TOKEN=existing_tok" in content
    kv = dict(
        line.split("=", 1)
        for line in content.splitlines()
        if line.strip() and not line.startswith("#") and "=" in line
    )
    assert kv["APP_PASSWORD_HASH"].startswith("$argon2id$")
    assert verify_password("MySecureDashPass!2026", kv["APP_PASSWORD_HASH"])
    first_enc_pw = kv["DATA_ENCRYPTION_PASSWORD"]
    assert len(first_enc_pw) >= 32
    assert first_enc_pw not in proc.stdout

    # Re-running without --force preserves DATA_ENCRYPTION_PASSWORD
    subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve().parent.parent / "scripts" / "init_secrets.py"),
            "--non-interactive",
            "--password-env",
            "TEST_DASH_PW",
            "--env-file",
            str(env_file),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    kv2 = dict(
        line.split("=", 1)
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#") and "=" in line
    )
    assert kv2["DATA_ENCRYPTION_PASSWORD"] == first_enc_pw
