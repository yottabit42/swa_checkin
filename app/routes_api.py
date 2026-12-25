"""Authenticated & CSRF-protected REST, SSE, and Web Push API routes."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from logger_setup import read_recent_logs
from models import (
    ACTIVE_TRIP_STATUSES,
    PushSubscribeRequest,
    ReservationCreateRequest,
    TripCreateRequest,
    TripUpdateRequest,
    _validate_engine_value,
    _validate_timezone_value,
    parse_checkin_datetime,
)

router = APIRouter(prefix="/api")


# ---------------------------------------------------------------------------
# Auth & CSRF Dependencies
# ---------------------------------------------------------------------------


def require_auth(request: Request) -> dict[str, Any]:
    """Ensure the request carries a valid authenticated session."""
    session = getattr(request.state, "session", None)
    if session is None:
        auth = getattr(request.app.state, "auth", None)
        if auth is not None:
            session = auth.get_current_session(request)
            request.state.session = session
    if session is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    return session


def require_csrf(
    request: Request,
    session: dict[str, Any] = Depends(require_auth),
) -> dict[str, Any]:
    """Enforce CSRF token + Origin/Sec-Fetch-Site verification on all mutating routes."""
    auth = request.app.state.auth
    if not auth.verify_csrf(request, session):
        raise HTTPException(status_code=403, detail="CSRF validation failed.")
    return session


# ---------------------------------------------------------------------------
# Flexible API Schemas
# ---------------------------------------------------------------------------


class ApiSettingsUpdateRequest(BaseModel):
    """Accepts both canonical DB keys and short UI/API aliases."""

    default_timezone: Optional[str] = None
    timezone: Optional[str] = None
    default_engine: Optional[str] = None
    engine_type: Optional[str] = None
    engine: Optional[str] = None
    default_poll_interval_seconds: Optional[float] = Field(default=None, ge=0.1, le=10.0)
    default_poll_interval: Optional[float] = Field(default=None, ge=0.1, le=10.0)
    poll_interval_seconds: Optional[float] = Field(default=None, ge=0.1, le=10.0)
    default_max_poll_seconds: Optional[float] = Field(default=None, ge=1.0, le=300.0)
    max_poll_seconds: Optional[float] = Field(default=None, ge=1.0, le=300.0)
    allow_debug_screenshots: Optional[bool] = None

    @field_validator("default_timezone", "timezone")
    @classmethod
    def _val_tz(cls, v: Optional[str]) -> Optional[str]:
        return _validate_timezone_value(v) if v is not None else None

    @field_validator("default_engine", "engine_type", "engine")
    @classmethod
    def _val_engine(cls, v: Optional[str]) -> Optional[str]:
        return _validate_engine_value(v) if v is not None else None

    def to_db_updates(self) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        tz = self.default_timezone or self.timezone
        if tz is not None:
            updates["default_timezone"] = tz
        eng = self.default_engine or self.engine_type or self.engine
        if eng is not None:
            updates["default_engine"] = eng
        poll = (
            self.default_poll_interval_seconds
            if self.default_poll_interval_seconds is not None
            else (
                self.default_poll_interval
                if self.default_poll_interval is not None
                else self.poll_interval_seconds
            )
        )
        if poll is not None:
            updates["default_poll_interval_seconds"] = float(poll)
        max_poll = (
            self.default_max_poll_seconds
            if self.default_max_poll_seconds is not None
            else self.max_poll_seconds
        )
        if max_poll is not None:
            updates["default_max_poll_seconds"] = float(max_poll)
        if self.allow_debug_screenshots is not None:
            updates["allow_debug_screenshots"] = bool(self.allow_debug_screenshots)
        return updates


class PushUnsubscribeRequest(BaseModel):
    endpoint: str = Field(..., min_length=1, max_length=2048)


# ---------------------------------------------------------------------------
# Trips & Reservations
# ---------------------------------------------------------------------------


@router.get("/trips")
async def list_trips(
    request: Request,
    _session: dict[str, Any] = Depends(require_auth),
):
    """Return all trips with strictly masked PNRs and passenger names."""
    db = request.app.state.db
    trips = await asyncio.to_thread(db.list_trips, False)
    return {"trips": trips}


@router.post("/trips", status_code=201)
async def create_trip(
    payload: TripCreateRequest,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Create an encrypted trip and arm its background check-in scheduler."""
    db = request.app.state.db
    manager = request.app.state.manager

    try:
        target_epoch = payload.get_target_epoch()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    reservations_input = [
        {
            "confirmation_number": r.confirmation_number,
            "first_name": r.first_name,
            "last_name": r.last_name,
        }
        for r in payload.reservations
    ]

    trip = await asyncio.to_thread(
        db.create_trip,
        payload.label,
        payload.checkin_time_str,
        payload.timezone,
        target_epoch,
        payload.engine_type,
        payload.lead_time_seconds,
        payload.poll_interval_seconds,
        payload.max_poll_seconds,
        reservations_input,
        False,
    )

    await manager.schedule_trip(trip["id"])
    refreshed = await asyncio.to_thread(db.get_trip, trip["id"], False)
    return refreshed or trip


@router.put("/trips/{trip_id}")
async def update_trip(
    trip_id: str,
    payload: TripUpdateRequest,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Edit a trip's schedule/settings/label and re-arm its scheduler."""
    db = request.app.state.db
    manager = request.app.state.manager

    existing = await asyncio.to_thread(db.get_trip, trip_id, False)
    if existing is None:
        raise HTTPException(status_code=404, detail="Trip not found.")

    updates: dict[str, Any] = {}
    if payload.label is not None:
        updates["label"] = payload.label
    if payload.checkin_time_str is not None:
        updates["checkin_time_str"] = payload.checkin_time_str
    if payload.timezone is not None:
        updates["timezone"] = payload.timezone
    if payload.engine_type is not None:
        updates["engine_type"] = payload.engine_type
    if payload.lead_time_seconds is not None:
        updates["lead_time_seconds"] = payload.lead_time_seconds
    if payload.poll_interval_seconds is not None:
        updates["poll_interval_seconds"] = payload.poll_interval_seconds
    if payload.max_poll_seconds is not None:
        updates["max_poll_seconds"] = payload.max_poll_seconds

    if "checkin_time_str" in updates or "timezone" in updates:
        effective_time = updates.get("checkin_time_str", existing["checkin_time_str"])
        effective_tz = updates.get("timezone", existing["timezone"])
        try:
            updates["target_epoch"] = parse_checkin_datetime(
                effective_time, effective_tz
            ).timestamp()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    updated = await asyncio.to_thread(db.update_trip, trip_id, **updates)
    if updated is None:
        raise HTTPException(status_code=404, detail="Trip not found.")

    if updated.get("reservations"):
        await manager.schedule_trip(trip_id)
        updated = await asyncio.to_thread(db.get_trip, trip_id, False) or updated

    return updated


@router.delete("/trips/{trip_id}")
async def delete_trip(
    trip_id: str,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Cancel any running scheduler task and permanently delete the trip."""
    manager = request.app.state.manager
    deleted = await manager.delete_trip(trip_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Trip not found.")
    return {"ok": True, "id": trip_id}


@router.post("/trips/{trip_id}/cancel")
async def cancel_trip(
    trip_id: str,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Cancel an armed or running trip."""
    manager = request.app.state.manager
    trip = await manager.cancel_trip(trip_id)
    if trip is None:
        raise HTTPException(status_code=404, detail="Trip not found.")
    return trip


@router.post("/trips/{trip_id}/arm")
async def arm_trip(
    trip_id: str,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Re-arm a trip in the background scheduler."""
    db = request.app.state.db
    manager = request.app.state.manager

    existing = await asyncio.to_thread(db.get_trip, trip_id, False)
    if existing is None:
        raise HTTPException(status_code=404, detail="Trip not found.")
    if not existing.get("reservations"):
        raise HTTPException(status_code=400, detail="Cannot arm a trip with no passengers.")

    await manager.schedule_trip(trip_id)
    refreshed = await asyncio.to_thread(db.get_trip, trip_id, False)
    return refreshed or existing


@router.post("/trips/{trip_id}/run-now")
async def run_trip_now(
    trip_id: str,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Execute check-in immediately regardless of scheduled check-in time."""
    db = request.app.state.db
    manager = request.app.state.manager

    existing = await asyncio.to_thread(db.get_trip, trip_id, False)
    if existing is None:
        raise HTTPException(status_code=404, detail="Trip not found.")
    if not existing.get("reservations"):
        raise HTTPException(status_code=400, detail="Cannot run a trip with no passengers.")

    await manager.run_trip_now(trip_id)
    refreshed = await asyncio.to_thread(db.get_trip, trip_id, False)
    return refreshed or existing


@router.post("/trips/{trip_id}/reservations", status_code=201)
async def add_reservation(
    trip_id: str,
    payload: ReservationCreateRequest,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Add an encrypted passenger/PNR to an existing trip."""
    db = request.app.state.db
    manager = request.app.state.manager

    existing = await asyncio.to_thread(db.get_trip, trip_id, False)
    if existing is None:
        raise HTTPException(status_code=404, detail="Trip not found.")

    try:
        res = await asyncio.to_thread(
            db.add_reservation_to_trip,
            trip_id,
            payload.confirmation_number,
            payload.first_name,
            payload.last_name,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Trip not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if existing.get("status") in ACTIVE_TRIP_STATUSES:
        await manager.schedule_trip(trip_id)
    else:
        masked_trip = await asyncio.to_thread(db.get_trip, trip_id, False)
        if masked_trip is not None:
            manager.publish_event("trip_updated", {"trip": masked_trip})

    return res


@router.delete("/trips/{trip_id}/reservations/{res_id}")
async def delete_reservation(
    trip_id: str,
    res_id: str,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Remove a passenger/PNR from a trip."""
    db = request.app.state.db
    manager = request.app.state.manager

    existing = await asyncio.to_thread(db.get_trip, trip_id, False)
    if existing is None:
        raise HTTPException(status_code=404, detail="Trip not found.")

    deleted = await asyncio.to_thread(db.delete_reservation, trip_id, res_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Reservation not found.")

    updated = await asyncio.to_thread(db.get_trip, trip_id, False)
    if updated is not None and existing.get("status") in ACTIVE_TRIP_STATUSES:
        if updated.get("reservations"):
            await manager.schedule_trip(trip_id)
        else:
            await manager.cancel_trip(trip_id)
    elif updated is not None:
        manager.publish_event("trip_updated", {"trip": updated})

    return {"ok": True, "id": res_id}


@router.post("/trips/{trip_id}/reservations/{res_id}/reveal")
async def reveal_reservation(
    trip_id: str,
    res_id: str,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Decrypt and return PNR & name ONLY on explicit CSRF-protected click-to-reveal."""
    db = request.app.state.db
    revealed = await asyncio.to_thread(db.reveal_reservation_pnr, trip_id, res_id)
    if revealed is None:
        raise HTTPException(status_code=404, detail="Reservation not found.")

    return JSONResponse(
        content=revealed,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


# ---------------------------------------------------------------------------
# Dry-Run Simulation
# ---------------------------------------------------------------------------


@router.post("/dry-run", status_code=201)
async def start_dry_run(
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Start an instant 8-second mock dry-run check-in simulation."""
    manager = request.app.state.manager
    trip = await manager.create_and_run_dry_run()
    return trip


# ---------------------------------------------------------------------------
# Live Server-Sent Events (SSE)
# ---------------------------------------------------------------------------


@router.get("/events")
async def sse_events(
    request: Request,
    _session: dict[str, Any] = Depends(require_auth),
):
    """Stream live redacted countdown ticks, phases, attempt results, and NTP updates."""
    manager = request.app.state.manager
    queue = manager.subscribe_events()

    async def event_generator():
        try:
            yield f"event: connected\ndata: {json.dumps({'status': 'connected'})}\n\n"
            yield f"event: ntp_status\ndata: {json.dumps(manager.get_ntp_status())}\n\n"

            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue

                if item is None:
                    yield f"event: logout_all\ndata: {json.dumps({'reason': 'revoked'})}\n\n"
                    break

                event_name = item.get("event", "message")
                data_json = json.dumps(item.get("data", {}))
                yield f"event: {event_name}\ndata: {data_json}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            manager.unsubscribe_events(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# NTP Clock Sync
# ---------------------------------------------------------------------------


@router.get("/ntp")
async def get_ntp(
    request: Request,
    _session: dict[str, Any] = Depends(require_auth),
):
    """Return current NTP synchronization status."""
    return request.app.state.manager.get_ntp_status()


@router.post("/ntp/sync")
async def sync_ntp(
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Force an immediate non-blocking NTP clock sync."""
    return await request.app.state.manager.force_ntp_sync()


# ---------------------------------------------------------------------------
# Settings & Redacted Logs
# ---------------------------------------------------------------------------


@router.get("/settings")
async def get_settings_endpoint(
    request: Request,
    _session: dict[str, Any] = Depends(require_auth),
):
    """Return current runtime scheduler defaults and debug screenshot toggle."""
    db = request.app.state.db
    settings = request.app.state.settings
    cfg = await asyncio.to_thread(db.get_app_settings)
    if settings.allow_debug_screenshots and not cfg.get("allow_debug_screenshots"):
        cfg["allow_debug_screenshots"] = True
    return cfg


@router.put("/settings")
async def update_settings_endpoint(
    payload: ApiSettingsUpdateRequest,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Update runtime defaults and debug screenshot flag."""
    db = request.app.state.db
    updates = payload.to_db_updates()
    updated = await asyncio.to_thread(db.update_app_settings, updates)
    return updated


@router.get("/logs")
async def get_logs(
    request: Request,
    lines: int = Query(default=100, ge=1, le=1000),
    _session: dict[str, Any] = Depends(require_auth),
):
    """Return recent redacted diagnostic log lines."""
    settings = request.app.state.settings
    text = await asyncio.to_thread(read_recent_logs, lines, settings.log_dir)
    return {"logs": text}


# ---------------------------------------------------------------------------
# Encrypted Debug Screenshots
# ---------------------------------------------------------------------------


@router.get("/trips/{trip_id}/screenshots")
async def list_trip_screenshots(
    trip_id: str,
    request: Request,
    _session: dict[str, Any] = Depends(require_auth),
):
    """List encrypted debug screenshot metadata for a trip."""
    db = request.app.state.db
    existing = await asyncio.to_thread(db.get_trip, trip_id, False)
    if existing is None:
        raise HTTPException(status_code=404, detail="Trip not found.")
    items = await asyncio.to_thread(db.list_screenshots_for_trip, trip_id)
    return {"screenshots": items}


@router.get("/screenshots/{screenshot_id}")
async def get_screenshot(
    screenshot_id: str,
    request: Request,
    _session: dict[str, Any] = Depends(require_auth),
):
    """Decrypt and return a debug screenshot PNG behind session authentication."""
    db = request.app.state.db
    settings = request.app.state.settings
    png_bytes = await asyncio.to_thread(
        db.get_encrypted_screenshot, screenshot_id, settings.screenshot_dir
    )
    if png_bytes is None:
        raise HTTPException(status_code=404, detail="Screenshot not found.")
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": "inline",
        },
    )


# ---------------------------------------------------------------------------
# Web Push Notifications (Zero-PII)
# ---------------------------------------------------------------------------


@router.get("/push/vapid-public-key")
async def get_vapid_public_key(
    request: Request,
    _session: dict[str, Any] = Depends(require_auth),
):
    """Return the VAPID applicationServerKey (base64url)."""
    push_service = request.app.state.push_service
    key = await asyncio.to_thread(push_service.get_public_key)
    return {"public_key": key}


@router.post("/push/subscribe")
async def subscribe_push(
    payload: PushSubscribeRequest,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Persist an encrypted browser Web Push subscription."""
    parsed = urlparse(payload.endpoint)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise HTTPException(
            status_code=422, detail="Push subscription endpoint must be a valid https:// URL."
        )

    db = request.app.state.db
    user_agent = (request.headers.get("user-agent") or "")[:512]
    sub_id = await asyncio.to_thread(
        db.upsert_push_subscription,
        payload.endpoint,
        payload.keys.p256dh,
        payload.keys.auth,
        user_agent,
    )
    return {"ok": True, "id": sub_id}


@router.post("/push/unsubscribe")
async def unsubscribe_push(
    payload: PushUnsubscribeRequest,
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Remove a Web Push subscription."""
    db = request.app.state.db
    deleted = await asyncio.to_thread(db.delete_push_subscription, payload.endpoint)
    return {"ok": True, "deleted": deleted}


@router.post("/push/test")
async def test_push(
    request: Request,
    _session: dict[str, Any] = Depends(require_csrf),
):
    """Send a zero-PII test Web Push notification to all subscribed browsers."""
    push_service = request.app.state.push_service
    result = await push_service.send_notification(
        title="SWA Auto Check-In Test",
        body="Zero-PII browser notifications are configured and active.",
        tag="swa-test",
        url="/",
    )
    return {"ok": True, "result": result}
