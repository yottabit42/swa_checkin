"""FastAPI application factory, security middlewares, and lifespan wiring."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.auth import AuthService, CloudflareAccessVerifier
from app.config import Settings, load_settings
from app.database import EncryptedDatabase
from app.manager import TripSchedulerManager
from app.push import WebPushService
from app.routes_api import router as api_router
from app.routes_auth import router as auth_router
from app.routes_ui import STATIC_DIR, router as ui_router
from logger_setup import get_logger, setup_diagnostic_logging

logger = get_logger("web")

STRICT_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "worker-src 'self'; "
    "manifest-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

_DISABLED_DOCS_PATHS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})
_UNAUTH_ALLOWLIST_EXACT = frozenset({"/api/health", "/login", "/sw.js", "/manifest.webmanifest"})
_STATIC_CACHE_EXACT = frozenset({"/sw.js", "/manifest.webmanifest"})


def _is_static_path(path: str) -> bool:
    return path.startswith("/static/") or path in _STATIC_CACHE_EXACT


class SecurityHeadersMiddleware:
    """Pure ASGI middleware enforcing strict security headers on EVERY HTTP response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        is_static = _is_static_path(path)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", []))
                # Strip any server header and prepare to set strict security headers
                override_names = {
                    b"server",
                    b"content-security-policy",
                    b"strict-transport-security",
                    b"x-content-type-options",
                    b"x-frame-options",
                    b"referrer-policy",
                    b"permissions-policy",
                }
                if not is_static:
                    override_names.add(b"cache-control")

                filtered = [
                    (k, v) for (k, v) in raw_headers if k.lower() not in override_names
                ]
                filtered.extend(
                    [
                        (b"content-security-policy", STRICT_CSP.encode("ascii")),
                        (
                            b"strict-transport-security",
                            b"max-age=63072000; includeSubDomains",
                        ),
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-frame-options", b"DENY"),
                        (b"referrer-policy", b"no-referrer"),
                        (
                            b"permissions-policy",
                            b"camera=(), microphone=(), geolocation=()",
                        ),
                    ]
                )
                if not is_static:
                    filtered.append((b"cache-control", b"no-store"))

                message = {**message, "headers": filtered}
            await send(message)

        await self.app(scope, receive, send_with_headers)


class CloudflareAccessMiddleware:
    """Opt-in Cloudflare Access JWT enforcement on all routes except /api/health."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path == "/api/health":
            await self.app(scope, receive, send)
            return

        fastapi_app = scope.get("app")
        verifier: Optional[CloudflareAccessVerifier] = (
            getattr(fastapi_app.state, "cf_verifier", None) if fastapi_app else None
        )
        if verifier is None:
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        ok, claims, err_msg = await verifier.verify_request(request)
        if not ok:
            has_header = bool(
                request.headers.get("cf-access-jwt-assertion")
                or request.headers.get("Cf-Access-Jwt-Assertion")
            )
            status_code = 403 if has_header else 401
            resp = JSONResponse(
                {"detail": err_msg or "Cloudflare Access verification failed."},
                status_code=status_code,
            )
            await resp(scope, receive, send)
            return

        scope.setdefault("state", {})["cf_access_claims"] = claims
        await self.app(scope, receive, send)


class SessionAuthMiddleware:
    """Deny-by-default session gate with strict unauthenticated allowlist."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")

        # Keep OpenAPI/Swagger/ReDoc disabled and returning 404 even unauthenticated
        if path in _DISABLED_DOCS_PATHS:
            resp = JSONResponse({"detail": "Not Found"}, status_code=404)
            await resp(scope, receive, send)
            return

        if path in _UNAUTH_ALLOWLIST_EXACT or path.startswith("/static/"):
            await self.app(scope, receive, send)
            return

        fastapi_app = scope.get("app")
        auth: Optional[AuthService] = (
            getattr(fastapi_app.state, "auth", None) if fastapi_app else None
        )
        if auth is None:
            resp = JSONResponse({"detail": "Service initializing."}, status_code=503)
            await resp(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        session = auth.get_current_session(request)
        if session is None:
            if path.startswith("/api/") or path in ("/logout", "/logout-all"):
                resp = JSONResponse(
                    {"detail": "Authentication required."}, status_code=401
                )
            else:
                resp = RedirectResponse(url="/login", status_code=302)
            await resp(scope, receive, send)
            return

        scope.setdefault("state", {})["session"] = session
        await self.app(scope, receive, send)


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    """Create and configure a FastAPI instance (cleanly injectable for tests)."""
    configured_settings = settings

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        active_settings = configured_settings or load_settings()
        setup_diagnostic_logging(log_dir=active_settings.log_dir, force=True)

        db = EncryptedDatabase(
            db_path=active_settings.db_path,
            encryption_password=active_settings.data_encryption_password,
        )
        auth = AuthService(db=db, settings=active_settings)
        push_service = WebPushService(db=db, settings=active_settings)
        manager = TripSchedulerManager(
            db=db,
            settings=active_settings,
            push_service=push_service,
        )

        cf_verifier: Optional[CloudflareAccessVerifier] = None
        if active_settings.cf_access_team_domain and active_settings.cf_access_aud:
            cf_verifier = CloudflareAccessVerifier(
                team_domain=active_settings.cf_access_team_domain,
                aud=active_settings.cf_access_aud,
            )

        app.state.settings = active_settings
        app.state.db = db
        app.state.auth = auth
        app.state.push_service = push_service
        app.state.manager = manager
        app.state.cf_verifier = cf_verifier

        await manager.start()
        try:
            yield
        finally:
            try:
                await manager.stop()
            finally:
                db.close()

    app = FastAPI(
        title="SWA Auto Check-In",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    # Middleware stack (last added = outermost):
    # Request flow: SecurityHeaders -> CloudflareAccess -> SessionAuth -> Router
    app.add_middleware(SessionAuthMiddleware)
    app.add_middleware(CloudflareAccessMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(auth_router)
    app.include_router(api_router)
    app.include_router(ui_router)

    return app


_lazy_app: Optional[FastAPI] = None


def __getattr__(name: str) -> Any:
    """Lazily instantiate module-level `app` for uvicorn without failing on test imports."""
    global _lazy_app
    if name == "app":
        if _lazy_app is None:
            _lazy_app = create_app()
        return _lazy_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
