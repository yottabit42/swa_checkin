"""Authentication, progressive lockout, CSRF, CSP/headers, Cloudflare Access, and PNR masking tests."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.auth import CloudflareAccessVerifier, extract_client_ip, hash_password
from app.config import Settings
from app.main import create_app

TEST_PASSWORD = "MasterLoginPass!2026"
TEST_ENC_PASSWORD = "VaultEncryptionSecretPassphrase!2026"


def _make_settings(
    tmp_path: Path,
    *,
    cookie_secure: bool = False,
    trust_cf_headers: bool = True,
    cf_access_team_domain: str = "",
    cf_access_aud: str = "",
    public_origin: str = "http://testserver",
) -> Settings:
    return Settings(
        app_password_hash=hash_password(TEST_PASSWORD),
        data_encryption_password=TEST_ENC_PASSWORD,
        data_dir=tmp_path,
        cookie_secure=cookie_secure,
        trust_cf_headers=trust_cf_headers,
        cf_access_team_domain=cf_access_team_domain,
        cf_access_aud=cf_access_aud,
        public_origin=public_origin,
    )


def _assert_security_headers(resp, *, is_static: bool = False) -> None:
    csp = resp.headers.get("content-security-policy", "")
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp
    assert "style-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp
    assert "unsafe-eval" not in csp
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("referrer-policy") == "no-referrer"
    assert "max-age=" in resp.headers.get("strict-transport-security", "")
    assert "camera=()" in resp.headers.get("permissions-policy", "")
    assert "server" not in {k.lower() for k in resp.headers.keys()}
    if not is_static:
        assert "no-store" in resp.headers.get("cache-control", "")


def _login_json(client: TestClient, password: str = TEST_PASSWORD, headers: dict | None = None):
    return client.post(
        "/login",
        json={"password": password},
        headers={"Accept": "application/json", **(headers or {})},
    )


def test_unauthenticated_gates_health_and_disabled_docs(tmp_path: Path):
    settings = _make_settings(tmp_path, cookie_secure=False)
    app = create_app(settings)

    with TestClient(app) as client:
        # / redirects to /login
        r_root = client.get("/", follow_redirects=False)
        assert r_root.status_code == 302
        assert r_root.headers["location"] == "/login"
        _assert_security_headers(r_root)

        # /api/* returns 401
        for method, path in (
            ("GET", "/api/trips"),
            ("GET", "/api/events"),
            ("GET", "/api/settings"),
            ("GET", "/api/logs"),
            ("POST", "/api/dry-run"),
            ("POST", "/logout"),
            ("POST", "/logout-all"),
        ):
            r = client.request(method, path)
            assert r.status_code == 401, f"{method} {path} returned {r.status_code}"
            _assert_security_headers(r)

        # /api/health returns {"status": "ok"} ONLY
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json() == {"status": "ok"}
        _assert_security_headers(r_health)

        # OpenAPI / Swagger / ReDoc return 404 (unauthenticated)
        for doc_path in ("/docs", "/redoc", "/openapi.json"):
            r_doc = client.get(doc_path)
            assert r_doc.status_code == 404, f"{doc_path} returned {r_doc.status_code}"
            _assert_security_headers(r_doc)

        # /login, /sw.js, /manifest.webmanifest, /static/styles.css accessible
        r_login = client.get("/login")
        assert r_login.status_code == 200
        _assert_security_headers(r_login)

        r_sw = client.get("/sw.js")
        assert r_sw.status_code == 200
        assert r_sw.headers.get("service-worker-allowed") == "/"
        _assert_security_headers(r_sw, is_static=True)

        # Authenticate and verify docs still return 404
        r_auth = _login_json(client)
        assert r_auth.status_code == 200
        for doc_path in ("/docs", "/redoc", "/openapi.json"):
            assert client.get(doc_path).status_code == 404


def test_argon2id_login_cookie_flags_secure_and_insecure(tmp_path: Path):
    # 1. cookie_secure=False (local HTTP dev)
    app_dev = create_app(_make_settings(tmp_path / "dev", cookie_secure=False))
    with TestClient(app_dev) as client:
        r_bad = _login_json(client, password="WrongPassword!")
        assert r_bad.status_code == 401
        _assert_security_headers(r_bad)

        r_ok = _login_json(client, password=TEST_PASSWORD)
        assert r_ok.status_code == 200
        set_cookie = r_ok.headers.get("set-cookie", "")
        assert "swa_session=" in set_cookie
        assert "__Host-swa_session=" not in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=strict" in set_cookie or "SameSite=Strict" in set_cookie
        assert "Path=/" in set_cookie
        _assert_security_headers(r_ok)

    # 2. cookie_secure=True (production HTTPS / Cloudflare Tunnel)
    app_prod = create_app(
        _make_settings(
            tmp_path / "prod",
            cookie_secure=True,
            public_origin="https://swa.example.com",
        )
    )
    with TestClient(app_prod, base_url="https://swa.example.com") as client:
        r_ok = _login_json(client, password=TEST_PASSWORD)
        assert r_ok.status_code == 200
        set_cookie = r_ok.headers.get("set-cookie", "")
        assert "__Host-swa_session=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "Secure" in set_cookie
        assert "SameSite=strict" in set_cookie or "SameSite=Strict" in set_cookie
        assert "Path=/" in set_cookie
        # __Host- cookies must NEVER specify Domain=
        assert "Domain=" not in set_cookie


def test_extract_client_ip_trusts_cf_header_only_from_private_or_loopback_peer(tmp_path: Path):
    settings = _make_settings(tmp_path, trust_cf_headers=True)

    # Loopback peer -> trusts CF-Connecting-IP
    req_loopback = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"CF-Connecting-IP": "198.51.100.42"},
    )
    assert extract_client_ip(req_loopback, settings) == "198.51.100.42"

    # Docker private bridge peer -> trusts CF-Connecting-IP
    req_docker = SimpleNamespace(
        client=SimpleNamespace(host="172.18.0.3"),
        headers={"CF-Connecting-IP": "203.0.113.7"},
    )
    assert extract_client_ip(req_docker, settings) == "203.0.113.7"

    # Untrusted public peer -> IGNORES spoofed CF-Connecting-IP and returns real peer IP
    # (Use real globally routable IP 93.184.216.34; Python marks RFC5737 TEST-NET is_private=True)
    req_public = SimpleNamespace(
        client=SimpleNamespace(host="93.184.216.34"),
        headers={"CF-Connecting-IP": "198.51.100.99"},
    )
    assert extract_client_ip(req_public, settings) == "93.184.216.34"

    # Malformed CF-Connecting-IP from private peer -> falls back to peer IP
    req_malformed = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"CF-Connecting-IP": "not-an-ip; drop table"},
    )
    assert extract_client_ip(req_malformed, settings) == "127.0.0.1"


def test_progressive_brute_force_lockout_and_cf_ip_isolation(tmp_path: Path):
    settings = _make_settings(tmp_path, cookie_secure=False, trust_cf_headers=True)
    app = create_app(settings)

    # TestClient defaults peer host to "testclient" (non-IP); test with loopback peer
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        # 4 failures return 401; 5th failure triggers 300s lockout (429 + Retry-After)
        for i in range(4):
            r = _login_json(
                client,
                password="bad-password",
                headers={"CF-Connecting-IP": "198.51.100.10"},
            )
            assert r.status_code == 401, f"Attempt {i+1} expected 401, got {r.status_code}"

        r5 = _login_json(
            client,
            password="bad-password",
            headers={"CF-Connecting-IP": "198.51.100.10"},
        )
        assert r5.status_code == 429
        assert int(r5.headers.get("retry-after", "0")) >= 290
        _assert_security_headers(r5)

        # Even correct password from the locked-out IP must be rejected with 429
        r_good_blocked = _login_json(
            client,
            password=TEST_PASSWORD,
            headers={"CF-Connecting-IP": "198.51.100.10"},
        )
        assert r_good_blocked.status_code == 429

        # A different client IP behind the trusted Cloudflare proxy can still log in
        r_other = _login_json(
            client,
            password=TEST_PASSWORD,
            headers={"CF-Connecting-IP": "198.51.100.20"},
        )
        assert r_other.status_code == 200

    # Untrusted public peer CANNOT bypass lockout by rotating spoofed CF-Connecting-IP
    with TestClient(app, client=("93.184.216.88", 50000)) as public_client:
        for i in range(4):
            r = _login_json(
                public_client,
                password="bad-password",
                headers={"CF-Connecting-IP": f"198.51.100.{100 + i}"},
            )
            assert r.status_code == 401
        r5 = _login_json(
            public_client,
            password="bad-password",
            headers={"CF-Connecting-IP": "198.51.100.200"},
        )
        assert r5.status_code == 429


def test_csrf_protection_blocks_missing_token_wrong_token_and_bad_origin(tmp_path: Path):
    settings = _make_settings(tmp_path, cookie_secure=False, public_origin="http://testserver")
    app = create_app(settings)

    future_dt = (datetime.now(ZoneInfo("America/Chicago")) + timedelta(days=2)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    trip_payload = {
        "label": "CSRF Test Flight",
        "checkin_time_str": future_dt,
        "timezone": "America/Chicago",
        "engine_type": "mock",
        "reservations": [
            {"confirmation_number": "CSR123", "first_name": "Jane", "last_name": "Doe"}
        ],
    }

    with TestClient(app) as client:
        login_resp = _login_json(client)
        assert login_resp.status_code == 200
        csrf = login_resp.json()["csrf_token"]

        # 1. Missing X-CSRF-Token -> 403
        r_no_tok = client.post("/api/trips", json=trip_payload)
        assert r_no_tok.status_code == 403
        _assert_security_headers(r_no_tok)

        # 2. Wrong X-CSRF-Token -> 403
        r_bad_tok = client.post(
            "/api/trips",
            json=trip_payload,
            headers={"X-CSRF-Token": "wrong-csrf-token"},
        )
        assert r_bad_tok.status_code == 403

        # 3. Valid X-CSRF-Token but evil Origin -> 403
        r_bad_origin = client.post(
            "/api/trips",
            json=trip_payload,
            headers={"X-CSRF-Token": csrf, "Origin": "https://evil.attacker.example"},
        )
        assert r_bad_origin.status_code == 403

        # 4. Valid X-CSRF-Token but cross-site Sec-Fetch-Site -> 403
        r_cross_site = client.post(
            "/api/trips",
            json=trip_payload,
            headers={"X-CSRF-Token": csrf, "Sec-Fetch-Site": "cross-site"},
        )
        assert r_cross_site.status_code == 403

        # 5. Valid X-CSRF-Token + valid Origin -> 201
        r_ok = client.post(
            "/api/trips",
            json=trip_payload,
            headers={"X-CSRF-Token": csrf, "Origin": "http://testserver"},
        )
        assert r_ok.status_code == 201
        trip_id = r_ok.json()["id"]

        # PUT and DELETE also enforce CSRF
        assert client.put(f"/api/trips/{trip_id}", json={"label": "Hacked"}).status_code == 403
        assert client.delete(f"/api/trips/{trip_id}").status_code == 403

        r_put = client.put(
            f"/api/trips/{trip_id}",
            json={"label": "Updated Label"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_put.status_code == 200
        assert r_put.json()["label"] == "Updated Label"

        r_del = client.delete(f"/api/trips/{trip_id}", headers={"X-CSRF-Token": csrf})
        assert r_del.status_code == 200


def test_logout_and_logout_all_revoke_sessions_immediately(tmp_path: Path):
    settings = _make_settings(tmp_path, cookie_secure=False)
    app = create_app(settings)

    with TestClient(app) as client_a, TestClient(app) as client_b:
        r_a = _login_json(client_a)
        r_b = _login_json(client_b)
        csrf_a = r_a.json()["csrf_token"]
        csrf_b = r_b.json()["csrf_token"]

        assert client_a.get("/api/trips").status_code == 200
        assert client_b.get("/api/trips").status_code == 200

        # Logout A requires CSRF
        assert client_a.post("/logout").status_code == 403

        # Logout A revokes A immediately, leaves B active
        r_out = client_a.post("/logout", headers={"X-CSRF-Token": csrf_a})
        assert r_out.status_code == 200
        assert client_a.get("/api/trips").status_code == 401
        assert client_b.get("/api/trips").status_code == 200

        # Re-login A so we have two active sessions again, then test /logout-all
        r_a2 = _login_json(client_a)
        csrf_a2 = r_a2.json()["csrf_token"]
        assert client_a.get("/api/trips").status_code == 200

        # Subscribe a dummy SSE queue to verify disconnect_all_streams() fires
        q = app.state.manager.subscribe_events()

        r_all = client_a.post("/logout-all", headers={"X-CSRF-Token": csrf_a2})
        assert r_all.status_code == 200
        assert r_all.json()["revoked"] >= 2

        # Both A and B are immediately revoked
        assert client_a.get("/api/trips").status_code == 401
        assert client_b.get("/api/trips").status_code == 401
        # SSE subscriber received None shutdown sentinel
        assert q.get_nowait() is None


def test_cloudflare_access_jwt_middleware_rs256_jwks(tmp_path: Path):
    team_domain = "example-team.cloudflareaccess.com"
    aud = "test-aud-tag-12345"

    # Generate RSA keypair for RS256 signing & JWKS
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk["kid"] = "cf-test-kid-1"
    public_jwk["alg"] = "RS256"
    public_jwk["use"] = "sig"

    wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    settings = _make_settings(
        tmp_path,
        cookie_secure=False,
        cf_access_team_domain=team_domain,
        cf_access_aud=aud,
    )
    app = create_app(settings)

    now = int(time.time())
    valid_jwt = jwt.encode(
        {
            "aud": [aud],
            "iss": f"https://{team_domain}",
            "sub": "user-uuid-123",
            "email": "pilot@example.com",
            "iat": now - 10,
            "exp": now + 300,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "cf-test-kid-1"},
    )
    expired_jwt = jwt.encode(
        {
            "aud": [aud],
            "iss": f"https://{team_domain}",
            "iat": now - 600,
            "exp": now - 10,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "cf-test-kid-1"},
    )
    forged_jwt = jwt.encode(
        {
            "aud": [aud],
            "iss": f"https://{team_domain}",
            "iat": now - 10,
            "exp": now + 300,
        },
        wrong_key,
        algorithm="RS256",
        headers={"kid": "cf-test-kid-1"},
    )
    wrong_aud_jwt = jwt.encode(
        {
            "aud": ["other-aud"],
            "iss": f"https://{team_domain}",
            "iat": now - 10,
            "exp": now + 300,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "cf-test-kid-1"},
    )

    mock_jwks_keys = {
        "cf-test-kid-1": jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(public_jwk))
    }

    with patch.object(
        CloudflareAccessVerifier,
        "_fetch_jwks",
        new=AsyncMock(return_value=mock_jwks_keys),
    ):
        with TestClient(app) as client:
            # /api/health bypasses CF Access for Docker healthcheck
            assert client.get("/api/health").status_code == 200

            # Missing header -> 401
            r_missing = client.get("/login")
            assert r_missing.status_code == 401
            _assert_security_headers(r_missing)

            # Invalid / expired / forged / wrong-aud JWTs -> 403
            for bad_tok in ("not.a.jwt", expired_jwt, forged_jwt, wrong_aud_jwt):
                r_bad = client.get("/login", headers={"Cf-Access-Jwt-Assertion": bad_tok})
                assert r_bad.status_code == 403

            # Valid RS256 JWT -> passes middleware and renders /login (200)
            r_ok = client.get("/login", headers={"Cf-Access-Jwt-Assertion": valid_jwt})
            assert r_ok.status_code == 200
            _assert_security_headers(r_ok)

            # Login + API call with valid CF Access JWT succeeds
            r_login = _login_json(client, headers={"Cf-Access-Jwt-Assertion": valid_jwt})
            assert r_login.status_code == 200
            r_trips = client.get("/api/trips", headers={"Cf-Access-Jwt-Assertion": valid_jwt})
            assert r_trips.status_code == 200


def test_pnr_masking_and_click_to_reveal(tmp_path: Path):
    settings = _make_settings(tmp_path, cookie_secure=False)
    app = create_app(settings)

    future_dt = (datetime.now(ZoneInfo("America/Chicago")) + timedelta(days=2)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    with TestClient(app) as client:
        csrf = _login_json(client).json()["csrf_token"]
        r_create = client.post(
            "/api/trips",
            json={
                "label": "Hawaii Vacation",
                "checkin_time_str": future_dt,
                "timezone": "America/Chicago",
                "engine_type": "mock",
                "reservations": [
                    {
                        "confirmation_number": "HI779K",
                        "first_name": "Amelia",
                        "last_name": "Earhart",
                    }
                ],
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert r_create.status_code == 201
        trip = r_create.json()
        trip_id = trip["id"]
        res_id = trip["reservations"][0]["id"]

        # GET /api/trips MUST mask PNR and passenger names
        r_list = client.get("/api/trips")
        assert r_list.status_code == 200
        body_text = r_list.text
        assert "HI779K" not in body_text
        assert "AMELIA" not in body_text.upper()
        assert "EARHART" not in body_text.upper()
        res_item = r_list.json()["trips"][0]["reservations"][0]
        assert res_item["pnr_masked"] == "HI***K"
        assert res_item["name_masked"] == "A*** E***"

        # Reveal requires CSRF
        r_rev_nocsrf = client.post(f"/api/trips/{trip_id}/reservations/{res_id}/reveal")
        assert r_rev_nocsrf.status_code == 403

        # Reveal with CSRF returns decrypted PNR & name with Cache-Control: no-store
        r_rev = client.post(
            f"/api/trips/{trip_id}/reservations/{res_id}/reveal",
            headers={"X-CSRF-Token": csrf},
        )
        assert r_rev.status_code == 200
        assert "no-store" in r_rev.headers.get("cache-control", "")
        revealed = r_rev.json()
        assert revealed["confirmation_number"] == "HI779K"
        assert revealed["first_name"] == "AMELIA"
        assert revealed["last_name"] == "EARHART"
