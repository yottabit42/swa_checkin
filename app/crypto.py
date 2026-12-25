"""Cryptographic primitives: Argon2id key derivation, AES-256-GCM field encryption, and PII masking."""

from __future__ import annotations

import hmac
import os

from argon2.low_level import Type, hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ARGON2_TIME_COST = 3
ARGON2_MEMORY_COST = 65536
ARGON2_PARALLELISM = 2
ARGON2_HASH_LEN = 32

NONCE_LENGTH = 12
GCM_TAG_LENGTH = 16

_SENTINEL_AAD = "meta:key_sentinel"
_SENTINEL_PLAINTEXT = b"swa-checkin-vault-sentinel-v1"


def derive_key(password: str, salt: bytes) -> bytes:
    """Derive a 32-byte AES-256 key from a password and salt using Argon2id."""
    if not isinstance(password, str) or not password:
        raise ValueError("Encryption password must be a non-empty string.")
    if not isinstance(salt, (bytes, bytearray)) or len(salt) < 16:
        raise ValueError("KDF salt must be at least 16 bytes.")

    return hash_secret_raw(
        secret=password.encode("utf-8"),
        salt=bytes(salt),
        time_cost=ARGON2_TIME_COST,
        memory_cost=ARGON2_MEMORY_COST,
        parallelism=ARGON2_PARALLELISM,
        hash_len=ARGON2_HASH_LEN,
        type=Type.ID,
    )


class FieldCipher:
    """Authenticated AES-256-GCM field cipher with per-field AAD binding."""

    def __init__(self, key: bytes) -> None:
        if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
            raise ValueError("FieldCipher requires a 32-byte key.")
        self._aesgcm = AESGCM(bytes(key))

    def encrypt_bytes(self, data: bytes, aad: str) -> bytes:
        """Encrypt raw bytes with a fresh 12-byte random nonce and AAD."""
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("data must be bytes.")
        nonce = os.urandom(NONCE_LENGTH)
        aad_bytes = aad.encode("utf-8") if aad else b""
        ciphertext = self._aesgcm.encrypt(nonce, bytes(data), aad_bytes)
        return nonce + ciphertext

    def decrypt_bytes(self, blob: bytes, aad: str) -> bytes:
        """Decrypt a nonce||ciphertext blob verifying its authentication tag and AAD."""
        if not isinstance(blob, (bytes, bytearray)) or len(blob) < (
            NONCE_LENGTH + GCM_TAG_LENGTH
        ):
            raise ValueError("Encrypted blob is truncated or invalid.")
        raw = bytes(blob)
        nonce = raw[:NONCE_LENGTH]
        ciphertext = raw[NONCE_LENGTH:]
        aad_bytes = aad.encode("utf-8") if aad else b""
        return self._aesgcm.decrypt(nonce, ciphertext, aad_bytes)

    def encrypt_str(self, plaintext: str, aad: str) -> bytes:
        """Encrypt a UTF-8 string with a fresh nonce and AAD."""
        return self.encrypt_bytes(plaintext.encode("utf-8"), aad)

    def decrypt_str(self, blob: bytes, aad: str) -> str:
        """Decrypt a blob back into a UTF-8 string."""
        return self.decrypt_bytes(blob, aad).decode("utf-8")

    def make_sentinel(self) -> bytes:
        """Create an encrypted sentinel blob used to verify vault key correctness."""
        return self.encrypt_bytes(_SENTINEL_PLAINTEXT, _SENTINEL_AAD)

    def verify_sentinel(self, blob: bytes) -> bool:
        """Verify that this cipher's key can decrypt the stored vault sentinel."""
        try:
            decrypted = self.decrypt_bytes(blob, _SENTINEL_AAD)
            return hmac.compare_digest(decrypted, _SENTINEL_PLAINTEXT)
        except (InvalidTag, ValueError, TypeError):
            return False


def mask_pnr(pnr: str) -> str:
    """Mask a confirmation number for safe display (e.g., 'AB1237' -> 'AB***7')."""
    clean = (pnr or "").strip().upper()
    if not clean:
        return ""
    if len(clean) >= 6:
        return f"{clean[:2]}***{clean[-1]}"
    if len(clean) >= 3:
        return f"{clean[0]}{'*' * (len(clean) - 2)}{clean[-1]}"
    return "*" * len(clean)


def mask_name(first_name: str, last_name: str) -> str:
    """Mask a passenger name for safe display (e.g., 'John', 'Doe' -> 'J*** D***')."""
    parts = []
    first = (first_name or "").strip()
    last = (last_name or "").strip()
    if first:
        parts.append(f"{first[0].upper()}***")
    if last:
        parts.append(f"{last[0].upper()}***")
    return " ".join(parts)
