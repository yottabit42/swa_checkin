"""Authentication, Argon2id password verification, IP extraction, CSRF, and Cloudflare Access JWT verification."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import secrets
import time
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
import jwt
from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.config import Settings
from app.database import EncryptedDatabase

_PASSWORD_HASHER = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=2,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)

_GLOBAL_FLOOD_KEY = "global:flood"
_GLOBAL_FLOOD_WINDOW_SECONDS = 300
_GLOBAL_FLOOD_THRESHOLD = 30
_GLOBAL_FLOOD_LOCKOUT_SECONDS = 300


def hash_password(plain: str) -> str:
    """Hash a plaintext password using Argon2id."""
    if not isinstance(plain, str) or not plain:
        raise ValueError("Password must be a non-empty string.")
    return _PASSWORD_HASHER.hash(plain)


def verify_password(plain: str, phc_hash: str) -> bool:
    """Verify a plaintext password against an Argon2id PHC hash."""
    if not isinstance(plain, str) or not isinstance(phc_hash, str) or not phc_hash:
        return False
    try:
        return bool(_PASSWORD_HASHER.verify(phc_hash, plain))
    except (VerifyMismatchError, VerificationError, InvalidHashError, ValueError):
        return False


def _is_trusted_proxy_peer(host: str) -> bool:
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_private or ip.is_loopback)


def extract_client_ip(request: Any, settings: Settings) -> str:
    """Extract client IP, trusting CF-Connecting-IP ONLY from private/loopback peers."""
    peer_host = ""
    client = getattr(request, "client", None)
    if client is not None and getattr(client, "host", None):
        peer_host = str(client.host).strip()

    if settings.trust_cf_headers and _is_trusted_proxy_peer(peer_host):
        headers = getattr(request, "headers", {}) or {}
        cf_ip = headers.get("cf-connecting-ip") or headers.get("CF-Connecting-IP")
        if cf_ip:
            candidate = str(cf_ip).strip()
            try:
                ipaddress.ip_address(candidate)
                return candidate
            except ValueError:
                pass

    return peer_host or "unknown"


def _normalize_origin(origin: str) -> str:
    parsed = urlparse((origin or "").strip())
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").lower()
    if not scheme or not hostname:
        return ""
    port = parsed.port
    if port is None or (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        return f"{scheme}://{hostname}"
    return f"{scheme}://{hostname}:{port}"


class CloudflareAccessVerifier:
    """Async RS256 JWT verifier for Cloudflare Access Cf-Access-Jwt-Assertion tokens."""

    def __init__(
        self,
        team_domain: str,
        aud: str,
        jwks_ttl_seconds: int = 3600,
    ) -> None:
        clean_domain = (team_domain or "").strip()
        for prefix in ("https://", "http://"):
            if clean_domain.lower().startswith(prefix):
                clean_domain = clean_domain[len(prefix) :]
                break
        self.team_domain = clean_domain.rstrip("/")
        self.aud = (aud or "").strip()
        self.issuer = f"https://{self.team_domain}"
        self.jwks_url = f"https://{self.team_domain}/cdn-cgi/access/certs"
        self._jwks_ttl = int(jwks_ttl_seconds)
        self._keys: dict[str, Any] = {}
        self._cache_expires_at: float = 0.0
        self._lock = asyncio.Lock()

    async def _fetch_jwks(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(self.jwks_url)
            response.raise_for_status()
            data = response.json()

        parsed_keys: dict[str, Any] = {}
        for jwk_dict in data.get("keys", []):
            kid = jwk_dict.get("kid")
            if not kid:
                continue
            parsed_keys[kid] = jwt.algorithms.RSAAlgorithm.from_jwk(
                json.dumps(jwk_dict)
            )
        return parsed_keys

    async def _get_signing_key(
        self, kid: Optional[str], force_refresh: bool = False
    ) -> Any:
        now = time.monotonic()
        if not force_refresh and now < self._cache_expires_at and self._keys:
            if kid and kid in self._keys:
                return self._keys[kid]
            if not kid and len(self._keys) == 1:
                return next(iter(self._keys.values()))

        async with self._lock:
            now = time.monotonic()
            if (
                force_refresh
                or now >= self._cache_expires_at
                or not self._keys
                or (kid and kid not in self._keys)
            ):
                self._keys = await self._fetch_jwks()
                self._cache_expires_at = time.monotonic() + self._jwks_ttl

            if kid and kid in self._keys:
                return self._keys[kid]
            if not kid and len(self._keys) == 1:
                return next(iter(self._keys.values()))
            raise ValueError("Unable to find matching Cloudflare Access signing key.")

    async def verify_token(self, token: str) -> dict[str, Any]:
        """Verify RS256 signature, audience, issuer, and expiry of a CF Access JWT."""
        if not isinstance(token, str) or not token.strip():
            raise ValueError("Missing Cloudflare Access JWT.")

        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256":
            raise ValueError("Unsupported JWT algorithm; expected RS256.")

        kid = header.get("kid")
        public_key = await self._get_signing_key(kid, force_refresh=False)
        claims = jwt.decode(
            token,
            key=public_key,
            algorithms=["RS256"],
            audience=self.aud,
            issuer=self.issuer,
            options={"require": ["exp", "aud", "iss"]},
        )
        return dict(claims)

    async def verify_request(
        self, request: Any
    ) -> tuple[bool, Optional[dict[str, Any]], Optional[str]]:
        """Validate Cf-Access-Jwt-Assertion on an incoming request."""
        headers = getattr(request, "headers", {}) or {}
        token = headers.get("cf-access-jwt-assertion") or headers.get(
            "Cf-Access-Jwt-Assertion"
        )
        if not token:
            return False, None, "Missing Cf-Access-Jwt-Assertion header."
        try:
            claims = await self.verify_token(str(token))
            return True, claims, None
        except Exception:
            return False, None, "Invalid Cloudflare Access token."


class AuthService:
    """Session management, password authentication with lockout, and CSRF enforcement."""

    def __init__(self, db: EncryptedDatabase, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    @property
    def cookie_name(self) -> str:
        return "__Host-swa_session" if self.settings.cookie_secure else "swa_session"

    def authenticate(
        self,
        password: str,
        client_ip: str,
        user_agent: str,
    ) -> tuple[bool, Optional[dict[str, Any]], Optional[str], int]:
        """Authenticate a login attempt, enforcing per-IP progressive lockout and global flood throttle.

        Returns (ok, session_info, error_message, retry_after_seconds).
        When ok is True, session_info contains raw_token, csrf_token, and cookie_name.
        """
        ip_key = f"ip:{client_ip}"

        global_locked, global_retry = self.db.check_lockout(_GLOBAL_FLOOD_KEY)
        if global_locked:
            return (
                False,
                None,
                "Too many login attempts. Please try again later.",
                global_retry,
            )

        ip_locked, ip_retry = self.db.check_lockout(ip_key)
        if ip_locked:
            return (
                False,
                None,
                "Too many failed login attempts. Please try again later.",
                ip_retry,
            )

        if verify_password(password, self.settings.app_password_hash):
            self.db.reset_auth_failures(ip_key)
            raw_token, csrf_token = self.db.create_session(
                ip=client_ip,
                user_agent=user_agent,
                idle_seconds=self.settings.session_idle_seconds,
                max_seconds=self.settings.session_max_seconds,
            )
            return (
                True,
                {
                    "raw_token": raw_token,
                    "csrf_token": csrf_token,
                    "cookie_name": self.cookie_name,
                },
                None,
                0,
            )

        # Small randomized delay on failure to deter timing/brute-force probes.
        time.sleep(0.05 + (secrets.randbelow(50) / 1000.0))

        _, ip_lockout = self.db.record_auth_failure(ip_key)
        _, global_lockout = self.db.record_flood_failure(
            _GLOBAL_FLOOD_KEY,
            window_seconds=_GLOBAL_FLOOD_WINDOW_SECONDS,
            threshold=_GLOBAL_FLOOD_THRESHOLD,
            lockout_seconds=_GLOBAL_FLOOD_LOCKOUT_SECONDS,
        )
        retry_after = max(ip_lockout, global_lockout)
        if retry_after > 0:
            return (
                False,
                None,
                "Too many failed login attempts. Please try again later.",
                retry_after,
            )
        return False, None, "Invalid password.", 0

    def get_current_session(self, request: Any) -> Optional[dict[str, Any]]:
        cookies = getattr(request, "cookies", {}) or {}
        raw_token = cookies.get(self.cookie_name)
        if not raw_token:
            return None
        return self.db.get_session_by_token(str(raw_token))

    def _allowed_origins(self, request: Any) -> set[str]:
        allowed: set[str] = set()
        pub = _normalize_origin(self.settings.public_origin)
        if pub:
            allowed.add(pub)

        headers = getattr(request, "headers", {}) or {}
        host = (headers.get("host") or headers.get("Host") or "").strip()
        if host:
            url = getattr(request, "url", None)
            req_scheme = (getattr(url, "scheme", None) or "http").lower()
            allowed.add(_normalize_origin(f"{req_scheme}://{host}"))
            if self.settings.cookie_secure:
                allowed.add(_normalize_origin(f"https://{host}"))
            xf_proto = (
                headers.get("x-forwarded-proto")
                or headers.get("X-Forwarded-Proto")
                or ""
            ).strip().lower()
            if xf_proto in ("http", "https"):
                allowed.add(_normalize_origin(f"{xf_proto}://{host}"))
        return {o for o in allowed if o}

    def verify_csrf(
        self,
        request: Any,
        session: Optional[dict[str, Any]],
        form_token: Optional[str] = None,
    ) -> bool:
        """Verify CSRF token (constant-time) and Origin/Sec-Fetch-Site headers."""
        if not session or not session.get("csrf_token"):
            return False

        headers = getattr(request, "headers", {}) or {}
        submitted = form_token or headers.get("x-csrf-token") or headers.get("X-CSRF-Token")
        if not submitted or not hmac.compare_digest(
            str(submitted), str(session["csrf_token"])
        ):
            return False

        sec_fetch_site = (
            headers.get("sec-fetch-site") or headers.get("Sec-Fetch-Site") or ""
        ).strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return False

        allowed_origins = self._allowed_origins(request)
        origin = (headers.get("origin") or headers.get("Origin") or "").strip()
        if origin:
            normalized = _normalize_origin(origin)
            if not normalized or normalized not in allowed_origins:
                return False
        else:
            referer = (headers.get("referer") or headers.get("Referer") or "").strip()
            if referer:
                normalized_ref = _normalize_origin(referer)
                if not normalized_ref or normalized_ref not in allowed_origins:
                    return False

        return True
