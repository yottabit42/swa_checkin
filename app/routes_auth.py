"""Authentication routes: /login, /logout, /logout-all."""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.auth import extract_client_ip
from app.routes_ui import templates

router = APIRouter()


def _prefers_html_redirect(request: Request) -> bool:
    """Return True only for browser HTML form navigations (Accept: text/html, not JSON)."""
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        return False
    accept = (request.headers.get("accept") or "").lower()
    return "text/html" in accept and "application/json" not in accept


def _set_session_cookie(response: Any, cookie_name: str, raw_token: str, settings: Any) -> None:
    response.set_cookie(
        key=cookie_name,
        value=raw_token,
        httponly=True,
        secure=bool(settings.cookie_secure),
        samesite="strict",
        path="/",
        max_age=int(settings.session_max_seconds),
    )


def _clear_session_cookie(response: Any, cookie_name: str, settings: Any) -> None:
    response.delete_cookie(
        key=cookie_name,
        path="/",
        httponly=True,
        secure=bool(settings.cookie_secure),
        samesite="strict",
    )


async def _extract_password(request: Request) -> str:
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        try:
            body = await request.json()
            if isinstance(body, dict) and isinstance(body.get("password"), str):
                return body["password"]
        except Exception:
            return ""
        return ""

    try:
        form = await request.form()
        val = form.get("password")
        return str(val) if val is not None else ""
    except Exception:
        return ""


async def _extract_form_csrf(request: Request) -> Optional[str]:
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        try:
            form = await request.form()
            token = form.get("csrf_token")
            return str(token) if token is not None else None
        except Exception:
            return None
    return None


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """Render login page, or redirect to / if already authenticated."""
    auth = request.app.state.auth
    session = auth.get_current_session(request)
    if session is not None:
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "csrf_token": "",
            "error": None,
            "locked_out": False,
            "retry_after": 0,
        },
    )


@router.post("/login")
async def login_submit(request: Request):
    """Verify master password (JSON or form), enforce progressive lockout, set HttpOnly session cookie."""
    auth = request.app.state.auth
    settings = request.app.state.settings
    wants_json = not _prefers_html_redirect(request) and (
        "application/json" in (request.headers.get("content-type") or "").lower()
        or "application/json" in (request.headers.get("accept") or "").lower()
    )

    password = await _extract_password(request)
    client_ip = extract_client_ip(request, settings)
    user_agent = (request.headers.get("user-agent") or "")[:512]

    ok, session_info, err_msg, retry_after = await asyncio.to_thread(
        auth.authenticate, password, client_ip, user_agent
    )

    if ok and session_info is not None:
        if wants_json:
            resp = JSONResponse(
                {"ok": True, "csrf_token": session_info["csrf_token"]},
                status_code=200,
            )
        else:
            resp = RedirectResponse(url="/", status_code=303)
        _set_session_cookie(resp, session_info["cookie_name"], session_info["raw_token"], settings)
        return resp

    if retry_after and retry_after > 0:
        headers = {"Retry-After": str(retry_after)}
        message = err_msg or "Too many failed login attempts. Please try again later."
        if wants_json:
            return JSONResponse(
                {"detail": message, "retry_after": retry_after},
                status_code=429,
                headers=headers,
            )
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "csrf_token": "",
                "error": message,
                "locked_out": True,
                "retry_after": retry_after,
            },
            status_code=429,
            headers=headers,
        )

    message = err_msg or "Invalid password."
    if wants_json:
        return JSONResponse({"detail": message}, status_code=401)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "csrf_token": "",
            "error": message,
            "locked_out": False,
            "retry_after": 0,
        },
        status_code=401,
    )


@router.post("/logout")
async def logout(request: Request):
    """Revoke current session and clear cookie (requires auth + CSRF)."""
    auth = request.app.state.auth
    db = request.app.state.db
    settings = request.app.state.settings

    session = getattr(request.state, "session", None) or auth.get_current_session(request)
    if session is None:
        return JSONResponse({"detail": "Authentication required."}, status_code=401)

    form_csrf = await _extract_form_csrf(request)
    if not auth.verify_csrf(request, session, form_token=form_csrf):
        return JSONResponse({"detail": "CSRF validation failed."}, status_code=403)

    raw_token = request.cookies.get(auth.cookie_name)
    if raw_token:
        db.delete_session(raw_token)

    if _prefers_html_redirect(request):
        resp = RedirectResponse(url="/login", status_code=303)
    else:
        resp = JSONResponse({"ok": True}, status_code=200)
    _clear_session_cookie(resp, auth.cookie_name, settings)
    return resp


@router.post("/logout-all")
async def logout_all(request: Request):
    """Revoke all sessions across all devices, disconnect SSE streams, and clear cookie."""
    auth = request.app.state.auth
    db = request.app.state.db
    manager = request.app.state.manager
    settings = request.app.state.settings

    session = getattr(request.state, "session", None) or auth.get_current_session(request)
    if session is None:
        return JSONResponse({"detail": "Authentication required."}, status_code=401)

    form_csrf = await _extract_form_csrf(request)
    if not auth.verify_csrf(request, session, form_token=form_csrf):
        return JSONResponse({"detail": "CSRF validation failed."}, status_code=403)

    revoked = db.delete_all_sessions()
    if manager is not None:
        manager.disconnect_all_streams()

    if _prefers_html_redirect(request):
        resp = RedirectResponse(url="/login", status_code=303)
    else:
        resp = JSONResponse({"ok": True, "revoked": revoked}, status_code=200)
    _clear_session_cookie(resp, auth.cookie_name, settings)
    return resp
