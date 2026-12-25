"""UI and PWA root-scope asset routes."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
async def dashboard_page(request: Request):
    """Render the authenticated check-in dashboard."""
    session = getattr(request.state, "session", None)
    if session is None:
        return RedirectResponse(url="/login", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "csrf_token": session.get("csrf_token", ""),
        },
    )


@router.get("/sw.js")
async def service_worker():
    """Serve the Service Worker at root scope with Service-Worker-Allowed: /."""
    return FileResponse(
        path=STATIC_DIR / "sw.js",
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-cache",
        },
    )


@router.get("/manifest.webmanifest")
async def web_manifest():
    """Serve the PWA Web App Manifest."""
    return FileResponse(
        path=STATIC_DIR / "manifest.webmanifest",
        media_type="application/manifest+json",
    )
