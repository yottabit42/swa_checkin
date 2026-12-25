"""Persistent multi-trip background scheduler manager, SSE event bus, and janitor service."""

from __future__ import annotations

import asyncio
from datetime import datetime
import time
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from app.config import Settings
from app.database import EncryptedDatabase
from app.push import WebPushService
from app.redaction import get_redactor
from logger_setup import get_logger
from models import (
    CheckInAttemptResult,
    CheckInSchedule,
    CheckInStatus,
    Passenger,
    Reservation,
    TripStatus,
)
from ntp_sync import NTPClockSynchronizer, get_clock
from scheduler import CheckInScheduler

logger = get_logger("manager")

JANITOR_INTERVAL_SECONDS = 3600.0  # Hourly retention & expired data purge
DRY_RUN_LEAD_SECONDS = 8.0
DRY_RUN_RETENTION_SECONDS = 3600.0  # 1 hour auto-purge for dry-run trips

_PHASE_TO_TRIP_STATUS: Dict[str, str] = {
    "PREFLIGHT_CHECK": TripStatus.PREFLIGHT.value,
    "COUNTDOWN": TripStatus.COUNTDOWN.value,
    "PREPARING_BROWSER": TripStatus.PREPARING.value,
    "ARMED": TripStatus.ARMED.value,
    "POLLING": TripStatus.POLLING.value,
}


def _redact_payload(obj: Any) -> Any:
    """Recursively scrubs strings in SSE payloads via the global redactor."""
    redactor = get_redactor()
    if isinstance(obj, str):
        return redactor.redact(obj)
    if isinstance(obj, dict):
        return {k: _redact_payload(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_payload(v) for v in obj]
    return obj


class TripSchedulerManager:
    """Manages persistent multi-trip background check-in tasks, SSE streaming, NTP sync, and retention cleanup."""

    def __init__(
        self,
        db: EncryptedDatabase,
        settings: Settings,
        push_service: WebPushService,
        clock: Optional[NTPClockSynchronizer] = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.push_service = push_service
        self.clock = clock or get_clock()

        self._tasks: Dict[str, asyncio.Task] = {}
        self._schedulers: Dict[str, CheckInScheduler] = {}
        self._subscribers: Set[asyncio.Queue] = set()
        self._janitor_task: Optional[asyncio.Task] = None
        self._running: bool = False
        self._op_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Syncs NTP clock, runs initial purge, restores active trips from DB, and starts hourly janitor."""
        if self._running:
            return
        self._running = True
        logger.info("Starting TripSchedulerManager...")

        # 1. Non-blocking NTP sync
        try:
            await asyncio.to_thread(self.clock.sync)
        except Exception as e:
            logger.warning("Startup NTP sync failed (continuing with local clock): %s", e)

        # 2. Initial retention cleanup on startup
        try:
            purge_stats = await asyncio.to_thread(
                self.db.purge_expired_data,
                time.time(),
                self.settings.screenshot_dir,
            )
            if any(purge_stats.values()):
                logger.info("Startup retention purge completed: %s", purge_stats)
        except Exception as e:
            logger.error("Startup retention purge failed: %s", e)

        # 3. Reload and arm all non-terminal trips persisted in encrypted SQLite
        active_trips = await asyncio.to_thread(self.db.get_active_trips_for_scheduler)
        logger.info("Restoring %s active trip(s) from database...", len(active_trips))
        for trip in active_trips:
            try:
                await self.schedule_trip(trip["id"])
            except Exception as e:
                logger.error("Failed to restore trip %s on startup: %s", trip.get("id"), e)

        # 4. Start hourly janitor background loop
        self._janitor_task = asyncio.create_task(self._janitor_loop(), name="swa-janitor")
        self.publish_event("ntp_status", self.get_ntp_status())

    async def stop(self) -> None:
        """Cancels all active trip tasks and janitor loop and awaits clean shutdown."""
        if not self._running and not self._tasks and not self._janitor_task:
            return
        self._running = False
        logger.info("Stopping TripSchedulerManager (%s active task(s))...", len(self._tasks))

        # Stop janitor
        if self._janitor_task is not None:
            self._janitor_task.cancel()
            try:
                await self._janitor_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.debug("Janitor shutdown warning: %s", e)
            self._janitor_task = None

        # Signal all active schedulers and cancel tasks
        for sched in list(self._schedulers.values()):
            try:
                sched.cancel()
            except Exception:
                pass

        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        self._tasks.clear()
        self._schedulers.clear()
        self.disconnect_all_streams()
        logger.info("TripSchedulerManager stopped cleanly.")

    async def _janitor_loop(self) -> None:
        """Periodically purges expired trips, >24h screenshots, expired sessions, and stale lockouts."""
        try:
            while self._running:
                await asyncio.sleep(JANITOR_INTERVAL_SECONDS)
                if not self._running:
                    break
                try:
                    stats = await asyncio.to_thread(
                        self.db.purge_expired_data,
                        time.time(),
                        self.settings.screenshot_dir,
                    )
                    if any(stats.values()):
                        logger.info("Hourly janitor purged expired data: %s", stats)
                        self.publish_event("data_purged", stats)
                except Exception as e:
                    logger.error("Hourly janitor purge error: %s", e)
        except asyncio.CancelledError:
            return

    # ------------------------------------------------------------------
    # Trip Operations
    # ------------------------------------------------------------------

    def _screenshots_enabled(self) -> bool:
        try:
            app_cfg = self.db.get_app_settings()
            if app_cfg.get("allow_debug_screenshots"):
                return True
        except Exception:
            pass
        return bool(self.settings.allow_debug_screenshots)

    async def _cancel_task_only(self, trip_id: str) -> None:
        """Cancels and awaits any existing background task for trip_id without altering DB status."""
        sched = self._schedulers.pop(trip_id, None)
        if sched is not None:
            try:
                sched.cancel()
            except Exception:
                pass

        task = self._tasks.pop(trip_id, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.debug("Cancelled previous task for trip %s: %s", trip_id, e)

    async def schedule_trip(self, trip_id: str, immediate: bool = False) -> None:
        """Cancels any existing task for trip_id and starts a fresh background check-in task."""
        async with self._op_lock:
            await self._cancel_task_only(trip_id)

            trip = await asyncio.to_thread(self.db.get_trip, trip_id, True)
            if trip is None:
                logger.warning("Cannot schedule trip %s: not found.", trip_id)
                return

            raw_reservations = trip.get("reservations") or []
            if not raw_reservations:
                logger.warning("Trip %s has no reservations; leaving scheduled idle.", trip_id)
                return

            # Build engine Reservation objects and ensure all PII is registered in redactor
            redactor = get_redactor()
            all_already_succeeded = all(
                r.get("status") == CheckInStatus.SUCCESS.value for r in raw_reservations
            )
            reservations: List[Reservation] = []
            for r in raw_reservations:
                pnr = str(r["confirmation_number"])
                first_name = str(r["first_name"])
                last_name = str(r["last_name"])
                redactor.register_pnr(pnr)
                redactor.register_name(first_name, last_name)

                res_status = (
                    CheckInStatus.IDLE
                    if all_already_succeeded
                    else (
                        CheckInStatus.SUCCESS
                        if r.get("status") == CheckInStatus.SUCCESS.value
                        else CheckInStatus.IDLE
                    )
                )
                reservations.append(
                    Reservation(
                        id=str(r["id"]),
                        confirmation_number=pnr,
                        passenger=Passenger(first_name=first_name, last_name=last_name),
                        status=res_status,
                    )
                )

            schedule = CheckInSchedule(
                checkin_time_str=trip["checkin_time_str"],
                timezone=trip["timezone"],
                lead_time_seconds=float(trip.get("lead_time_seconds", 0.0)),
                poll_interval_seconds=float(trip.get("poll_interval_seconds", 0.5)),
                max_poll_seconds=float(trip.get("max_poll_seconds", 30.0)),
                engine_type=trip.get("engine_type", "browser"),
                headless=True,
            )

            # Reset trip status to SCHEDULED in DB when (re-)arming
            await asyncio.to_thread(
                self.db.update_trip_status,
                trip_id,
                TripStatus.SCHEDULED.value,
            )

            allow_screenshots = self._screenshots_enabled()
            last_phase_state = {"status": TripStatus.SCHEDULED.value, "last_tick_mono": 0.0}

            async def _on_tick(tick: dict) -> None:
                phase = str(tick.get("phase", ""))
                mapped_status = _PHASE_TO_TRIP_STATUS.get(phase)
                phase_changed = False
                if mapped_status and mapped_status != last_phase_state["status"]:
                    last_phase_state["status"] = mapped_status
                    phase_changed = True
                    await asyncio.to_thread(
                        self.db.update_trip_status,
                        trip_id,
                        mapped_status,
                    )

                now_mono = time.monotonic()
                if not phase_changed and phase == "ARMED" and (now_mono - last_phase_state["last_tick_mono"]) < 0.2:
                    return
                last_phase_state["last_tick_mono"] = now_mono

                payload = {
                    "trip_id": trip_id,
                    "phase": phase,
                    "status": last_phase_state["status"],
                    "seconds_remaining": tick.get("seconds_remaining"),
                    "target_epoch": tick.get("target_epoch"),
                    "current_atomic": tick.get("current_atomic"),
                    "clock_skew": tick.get("clock_skew"),
                    "attempt": tick.get("attempt"),
                    "pending_count": tick.get("pending_count"),
                    "engine": tick.get("engine"),
                }
                self.publish_event("trip_tick", payload)
                if phase_changed:
                    self.publish_event(
                        "trip_status",
                        {"trip_id": trip_id, "status": last_phase_state["status"]},
                    )

            async def _on_attempt_result(
                attempt_res: CheckInAttemptResult, res: Reservation
            ) -> None:
                checked_in_ts = (
                    float(attempt_res.timestamp)
                    if res.status == CheckInStatus.SUCCESS
                    else None
                )
                bp_dicts = [bp.model_dump() for bp in res.boarding_passes]
                await asyncio.to_thread(
                    self.db.update_reservation_result,
                    res.id,
                    res.status.value,
                    attempt_res.message,
                    bp_dicts,
                    checked_in_ts,
                )
                self.publish_event(
                    "attempt_result",
                    {
                        "trip_id": trip_id,
                        "reservation_id": res.id,
                        "attempt_number": attempt_res.attempt_number,
                        "status": res.status.value,
                        "message": attempt_res.message,
                        "positions": [bp.position_str for bp in res.boarding_passes if bp.position_str],
                        "timestamp": attempt_res.timestamp,
                    },
                )

            async def _on_screenshot(res_id: str, png_bytes: bytes, prefix: str) -> None:
                ss_id = await asyncio.to_thread(
                    self.db.save_encrypted_screenshot,
                    trip_id,
                    res_id,
                    png_bytes,
                    prefix,
                    self.settings.screenshot_dir,
                )
                self.publish_event(
                    "screenshot_saved",
                    {
                        "trip_id": trip_id,
                        "reservation_id": res_id,
                        "screenshot_id": ss_id,
                        "label": prefix,
                    },
                )

            scheduler = CheckInScheduler(
                reservations=reservations,
                schedule=schedule,
                engine_type=schedule.engine_type,
                headless=True,
                clock=self.clock,
                on_tick_callback=_on_tick,
                on_attempt_result_callback=_on_attempt_result,
                allow_screenshots=allow_screenshots,
                on_screenshot_callback=_on_screenshot if allow_screenshots else None,
                immediate=immediate,
            )

            task = asyncio.create_task(
                self._run_trip_task(
                    trip_id=trip_id,
                    trip_label=str(trip.get("label") or "Trip"),
                    is_dry_run=bool(trip.get("is_dry_run", False)),
                    scheduler=scheduler,
                ),
                name=f"swa-trip-{trip_id[:8]}",
            )
            self._schedulers[trip_id] = scheduler
            self._tasks[trip_id] = task

        masked_trip = await asyncio.to_thread(self.db.get_trip, trip_id, False)
        if masked_trip is not None:
            self.publish_event("trip_updated", {"trip": masked_trip})

    async def _run_trip_task(
        self,
        trip_id: str,
        trip_label: str,
        is_dry_run: bool,
        scheduler: CheckInScheduler,
    ) -> None:
        current_task = asyncio.current_task()
        try:
            results = await scheduler.run_async()
            if scheduler.is_cancelled:
                return

            # Ensure the trip still exists (wasn't deleted while running)
            existing = await asyncio.to_thread(self.db.get_trip, trip_id, False)
            if existing is None:
                return

            # Persist final state for all reservations (including timeout-failed ones)
            for res in results:
                checked_in_ts = (
                    res.checked_in_at.timestamp()
                    if res.checked_in_at is not None
                    else None
                )
                bp_dicts = [bp.model_dump() for bp in res.boarding_passes]
                await asyncio.to_thread(
                    self.db.update_reservation_result,
                    res.id,
                    res.status.value,
                    res.last_message,
                    bp_dicts,
                    checked_in_ts,
                )

            succeeded = [r for r in results if r.status == CheckInStatus.SUCCESS]
            total = len(results)
            if total > 0 and len(succeeded) == total:
                final_status = TripStatus.COMPLETED.value
            elif len(succeeded) > 0:
                final_status = TripStatus.PARTIAL.value
            else:
                final_status = TripStatus.FAILED.value

            now = time.time()
            retention_secs = (
                DRY_RUN_RETENTION_SECONDS
                if is_dry_run
                else float(self.settings.retention_days) * 86400.0
            )
            purge_after = now + retention_secs

            await asyncio.to_thread(
                self.db.update_trip_status,
                trip_id,
                final_status,
                now,
                purge_after,
            )

            masked_trip = await asyncio.to_thread(self.db.get_trip, trip_id, False)
            positions = [
                bp.position_str
                for r in results
                for bp in r.boarding_passes
                if bp.position_str
            ]

            self.publish_event(
                "trip_completed",
                {
                    "trip_id": trip_id,
                    "status": final_status,
                    "succeeded_count": len(succeeded),
                    "total_count": total,
                    "positions": positions,
                    "trip": masked_trip,
                },
            )

            await self._send_zero_pii_completion_push(
                trip_id=trip_id,
                trip_label=trip_label,
                final_status=final_status,
                succeeded_count=len(succeeded),
                total_count=total,
                positions=positions,
            )

        except asyncio.CancelledError:
            logger.info("Trip task %s cancelled cleanly.", trip_id)
            raise
        except Exception as e:
            logger.error("Unhandled error in trip task %s: %s", trip_id, e, exc_info=True)
            now = time.time()
            retention_secs = (
                DRY_RUN_RETENTION_SECONDS
                if is_dry_run
                else float(self.settings.retention_days) * 86400.0
            )
            try:
                await asyncio.to_thread(
                    self.db.update_trip_status,
                    trip_id,
                    TripStatus.FAILED.value,
                    now,
                    now + retention_secs,
                )
                masked_trip = await asyncio.to_thread(self.db.get_trip, trip_id, False)
                self.publish_event(
                    "trip_completed",
                    {
                        "trip_id": trip_id,
                        "status": TripStatus.FAILED.value,
                        "error": str(e)[:120],
                        "trip": masked_trip,
                    },
                )
                await self._send_zero_pii_completion_push(
                    trip_id=trip_id,
                    trip_label=trip_label,
                    final_status=TripStatus.FAILED.value,
                    succeeded_count=0,
                    total_count=len(scheduler.reservations),
                    positions=[],
                )
            except Exception as inner_err:
                logger.error("Failed recording trip failure for %s: %s", trip_id, inner_err)
        finally:
            if self._tasks.get(trip_id) is current_task:
                self._tasks.pop(trip_id, None)
            if self._schedulers.get(trip_id) is scheduler:
                self._schedulers.pop(trip_id, None)

    async def _send_zero_pii_completion_push(
        self,
        trip_id: str,
        trip_label: str,
        final_status: str,
        succeeded_count: int,
        total_count: int,
        positions: List[str],
    ) -> None:
        """Triggers Web Push notification containing ONLY trip label, status, and boarding positions."""
        pos_text = ", ".join(positions) if positions else "Confirmed"
        if final_status == TripStatus.COMPLETED.value:
            title = f"Check-In Complete: {trip_label}"
            body = f"All {succeeded_count}/{total_count} checked in. Boarding: {pos_text}"
        elif final_status == TripStatus.PARTIAL.value:
            title = f"Partial Check-In: {trip_label}"
            body = f"{succeeded_count}/{total_count} checked in. Boarding: {pos_text}"
        else:
            title = f"Check-In Failed: {trip_label}"
            body = f"Check-in did not succeed (0/{total_count}). Open dashboard for details."

        try:
            await self.push_service.send_notification(
                title=title,
                body=body,
                tag=f"trip-{trip_id[:8]}",
                url="/",
            )
        except Exception as e:
            logger.warning("Failed sending completion Web Push for trip %s: %s", trip_id, e)

    async def cancel_trip(self, trip_id: str) -> Optional[dict]:
        """Cancels running task for trip_id, marks trip CANCELLED in DB, and broadcasts SSE event."""
        async with self._op_lock:
            await self._cancel_task_only(trip_id)
            existing = await asyncio.to_thread(self.db.get_trip, trip_id, False)
            if existing is None:
                return None
            await asyncio.to_thread(
                self.db.update_trip_status,
                trip_id,
                TripStatus.CANCELLED.value,
            )
            masked_trip = await asyncio.to_thread(self.db.get_trip, trip_id, False)

        self.publish_event(
            "trip_status",
            {
                "trip_id": trip_id,
                "status": TripStatus.CANCELLED.value,
                "trip": masked_trip,
            },
        )
        return masked_trip

    async def delete_trip(self, trip_id: str) -> bool:
        """Cancels any running task for trip_id, deletes trip + encrypted screenshots, and notifies SSE clients."""
        async with self._op_lock:
            await self._cancel_task_only(trip_id)
            deleted = await asyncio.to_thread(
                self.db.delete_trip,
                trip_id,
                self.settings.screenshot_dir,
            )
        if deleted:
            self.publish_event("trip_deleted", {"trip_id": trip_id})
        return deleted

    async def run_trip_now(self, trip_id: str) -> None:
        """Immediately starts check-in execution for trip_id regardless of future target time."""
        await self.schedule_trip(trip_id, immediate=True)

    async def create_and_run_dry_run(self) -> dict:
        """Creates an 8-second mock dry-run trip (auto-purged in 1 hour) and arms it immediately."""
        app_cfg = await asyncio.to_thread(self.db.get_app_settings)
        tz_name = str(app_cfg.get("default_timezone") or "America/Chicago")
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz_name = "America/Chicago"
            tz = ZoneInfo(tz_name)

        now_atomic = self.clock.get_atomic_time()
        target_epoch = now_atomic + DRY_RUN_LEAD_SECONDS
        target_dt = datetime.fromtimestamp(target_epoch, tz=tz)
        checkin_time_str = target_dt.strftime("%Y-%m-%d %H:%M:%S")
        # Align target_epoch with the parsed datetime string for consistent UI countdowns
        aligned_epoch = target_dt.replace(microsecond=0).timestamp()
        if aligned_epoch <= now_atomic:
            aligned_epoch = target_epoch

        label = f"Dry-Run Simulation ({target_dt.strftime('%H:%M:%S')})"
        trip = await asyncio.to_thread(
            self.db.create_trip,
            label,
            checkin_time_str,
            tz_name,
            aligned_epoch,
            "mock",
            0.0,
            0.5,
            15.0,
            [
                {
                    "confirmation_number": "DRY123",
                    "first_name": "TEST",
                    "last_name": "TRAVELER",
                }
            ],
            True,
        )

        # Ensure dry-run trip auto-purges in 1 hour even if cancelled early
        await asyncio.to_thread(
            self.db.update_trip,
            trip["id"],
            purge_after=time.time() + DRY_RUN_RETENTION_SECONDS,
        )

        await self.schedule_trip(trip["id"])
        masked_trip = await asyncio.to_thread(self.db.get_trip, trip["id"], False)
        return masked_trip or trip

    def get_active_trip_ids(self) -> List[str]:
        """Returns IDs of trips currently armed/running in background asyncio tasks."""
        return [tid for tid, t in self._tasks.items() if not t.done()]

    # ------------------------------------------------------------------
    # Live SSE Event Bus
    # ------------------------------------------------------------------

    def subscribe_events(self, maxsize: int = 100) -> asyncio.Queue:
        """Registers a new SSE subscriber queue."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._subscribers.add(queue)
        return queue

    def unsubscribe_events(self, queue: asyncio.Queue) -> None:
        """Unregisters an SSE subscriber queue."""
        self._subscribers.discard(queue)

    def publish_event(self, event_type: str, payload: dict) -> None:
        """Non-blocking fan-out of strictly redacted events to all SSE subscribers (drops oldest if full)."""
        safe_payload = _redact_payload(payload)
        event = {
            "event": event_type,
            "data": safe_payload,
            "timestamp": time.time(),
        }
        for queue in list(self._subscribers):
            try:
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                queue.put_nowait(event)
            except Exception:
                pass

    def disconnect_all_streams(self) -> None:
        """Signals all active SSE streams to close immediately (e.g. on 'Log out all devices')."""
        subscribers = list(self._subscribers)
        self._subscribers.clear()
        for queue in subscribers:
            try:
                while not queue.empty():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                queue.put_nowait(None)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # NTP Status
    # ------------------------------------------------------------------

    def get_ntp_status(self) -> dict:
        """Returns current NTP clock synchronization status."""
        return self.clock.get_status_info()

    async def force_ntp_sync(self) -> dict:
        """Triggers an immediate non-blocking NTP sync and broadcasts updated status."""
        await asyncio.to_thread(self.clock.sync)
        status = self.get_ntp_status()
        self.publish_event("ntp_status", status)
        return status
