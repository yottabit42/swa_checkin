"""High-precision scheduling and polling engine for Southwest Airlines check-in with parallel PNR execution."""

from __future__ import annotations

import asyncio
from datetime import datetime
import inspect
import time
from typing import Any, Awaitable, Callable, List, Optional

from logger_setup import get_logger
from models import (
    CheckInAttemptResult,
    CheckInSchedule,
    CheckInStatus,
    Reservation,
)
from ntp_sync import NTPClockSynchronizer, get_clock
from swa_browser import PlaywrightSouthwestClient, ScreenshotCallback
from swa_client import MockSouthwestClient, SouthwestClient

logger = get_logger("scheduler")

# Start launching browser & pre-loading tabs 60 seconds before T so cold starts
# or peak-traffic page loads never push the first submit past exact check-in time T.
PREPARE_LEAD_SECONDS = 60.0
PERIODIC_NTP_RESYNC_SECONDS = 1800.0  # Re-sync NTP every 30 min during long overnight waits


class CheckInScheduler:
    def __init__(
        self,
        reservations: List[Reservation],
        schedule: CheckInSchedule,
        engine_type: str = "browser",  # "browser", "api", "mock"
        headless: bool = True,
        clock: Optional[NTPClockSynchronizer] = None,
        on_tick_callback: Optional[Callable[[dict], Any]] = None,
        on_attempt_result_callback: Optional[Callable[[CheckInAttemptResult, Reservation], Any]] = None,
        prepare_lead_seconds: float = PREPARE_LEAD_SECONDS,
        allow_screenshots: bool = False,
        on_screenshot_callback: Optional[ScreenshotCallback] = None,
        immediate: bool = False,
    ):
        self.reservations = reservations
        self.schedule = schedule
        self.engine_type = engine_type
        self.headless = headless
        self.clock = clock or get_clock()
        self.on_tick_callback = on_tick_callback
        self.on_attempt_result_callback = on_attempt_result_callback
        self.prepare_lead_seconds = max(5.0, float(prepare_lead_seconds))
        self.allow_screenshots = bool(allow_screenshots)
        self.on_screenshot_callback = on_screenshot_callback
        self.immediate = bool(immediate)

        if self.engine_type == "mock":
            self.client = MockSouthwestClient()
        elif self.engine_type == "api":
            self.client = SouthwestClient()
        else:
            self.client = PlaywrightSouthwestClient(
                headless=self.headless,
                allow_screenshots=self.allow_screenshots,
                on_screenshot_callback=self.on_screenshot_callback,
            )

        self._cancelled = False
        self._cancel_event: Optional[asyncio.Event] = None

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    def cancel(self) -> None:
        """Signals the scheduler to abort countdown, armed wait, or polling promptly."""
        self._cancelled = True
        if self._cancel_event is not None:
            try:
                self._cancel_event.set()
            except Exception:
                pass

    def run(self) -> List[Reservation]:
        """Synchronous entry point that runs the async scheduler lifecycle."""
        return asyncio.run(self.run_async())

    async def run_async(self) -> List[Reservation]:
        """Public async entry point for integrating with FastAPI / asyncio background tasks."""
        return await self._run_async()

    async def _interruptible_sleep(self, seconds: float) -> bool:
        """Sleeps up to `seconds`, waking immediately if cancel() is called.

        Returns True if cancelled, False if sleep completed normally.
        """
        if self._cancelled:
            return True
        if seconds <= 0:
            return False
        if self._cancel_event is None:
            await asyncio.sleep(seconds)
            return self._cancelled
        try:
            await asyncio.wait_for(self._cancel_event.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return self._cancelled

    async def _emit_tick(self, payload: dict) -> None:
        if not self.on_tick_callback:
            return
        try:
            res = self.on_tick_callback(payload)
            if inspect.isawaitable(res):
                await res
        except Exception as e:
            logger.debug("Tick callback error: %s", e)

    async def _emit_attempt_result(self, attempt_res: CheckInAttemptResult, reservation: Reservation) -> None:
        if not self.on_attempt_result_callback:
            return
        try:
            res = self.on_attempt_result_callback(attempt_res, reservation)
            if inspect.isawaitable(res):
                await res
        except Exception as e:
            logger.debug("Attempt result callback error: %s", e)

    async def _safe_close_client(self) -> None:
        """Safely closes the client whether close is sync or async."""
        if hasattr(self.client, "close"):
            try:
                res = self.client.close()
                if inspect.isawaitable(res):
                    await res
            except Exception as e:
                logger.error("Error closing client: %s", e)

    async def _sync_clock_nonblocking(self) -> None:
        """Synchronizes NTP off the event loop so HTTP/SSE handlers never stall."""
        try:
            await asyncio.to_thread(self.clock.sync)
        except Exception as e:
            logger.debug("Non-blocking NTP sync warning: %s", e)

    async def _run_preflight_check(self, start_epoch: float, target_epoch: float) -> None:
        """Runs browser pre-flight check, keeping the browser warm if T is imminent."""
        if not hasattr(self.client, "ensure_browser_ready") or self._cancelled:
            return

        now_atomic = self.clock.get_atomic_time()
        seconds_remaining = max(0.0, start_epoch - now_atomic)
        keep_open = seconds_remaining <= (self.prepare_lead_seconds + 30.0)

        await self._emit_tick({
            "phase": "PREFLIGHT_CHECK",
            "seconds_remaining": seconds_remaining,
            "target_epoch": target_epoch,
            "current_atomic": now_atomic,
            "clock_skew": self.clock.offset,
            "engine": self.engine_type,
        })

        fn = self.client.ensure_browser_ready
        try:
            sig = inspect.signature(fn)
            if "keep_open" in sig.parameters:
                preflight = fn(keep_open=keep_open)
            else:
                preflight = fn()
        except (TypeError, ValueError):
            preflight = fn()

        if inspect.isawaitable(preflight):
            await preflight

    async def _run_async(self) -> List[Reservation]:
        """Executes the complete scheduling lifecycle with parallel multi-PNR execution."""
        self._cancel_event = asyncio.Event()
        if self._cancelled:
            self._cancel_event.set()
            return self.reservations

        target_epoch = self.schedule.get_target_epoch()
        lead_time = self.schedule.lead_time_seconds  # default 0.0s
        poll_interval = self.schedule.poll_interval_seconds  # default 0.5s
        poll_window = max(1.0, float(self.schedule.max_poll_seconds))

        # 1. Initial Clock Sync (non-blocking)
        await self._sync_clock_nonblocking()
        last_ntp_resync = time.monotonic()
        now_atomic = self.clock.get_atomic_time()

        if self._cancelled:
            return self.reservations

        # Check if target time is in the past or explicitly forced immediate
        is_immediate = self.immediate or (target_epoch <= now_atomic)

        if is_immediate:
            logger.info(
                "Executing check-in immediately (target=%s, max_poll=%ss, engine=%s)...",
                self.schedule.checkin_time_str,
                poll_window,
                self.engine_type.upper(),
            )
            if self.immediate and target_epoch > now_atomic:
                target_epoch = now_atomic
            start_epoch = now_atomic
            stop_epoch = now_atomic + poll_window
        else:
            start_epoch = target_epoch - lead_time  # Exact check-in time T
            stop_epoch = target_epoch + poll_window

        logger.info(
            "Scheduling check-in run (Engine: %s) | Target: %s (%s) | Mode: %s | Parallel PNRs: %s | Interval: %ss | Prepare Lead: %.0fs",
            self.engine_type.upper(),
            self.schedule.checkin_time_str,
            self.schedule.timezone,
            "IMMEDIATE" if is_immediate else "COUNTDOWN",
            len(self.reservations),
            poll_interval,
            self.prepare_lead_seconds,
        )

        try:
            # 1b. Pre-flight browser verification BEFORE countdown starts
            if not is_immediate:
                await self._run_preflight_check(start_epoch, target_epoch)
                if self._cancelled:
                    return self.reservations

            # 2. Stage 1 & 2: Countdown & Parallel Pre-loading (Only if not immediate)
            if not is_immediate:
                prepare_epoch = start_epoch - self.prepare_lead_seconds
                while not self._cancelled:
                    now_atomic = self.clock.get_atomic_time()
                    time_left_to_start = start_epoch - now_atomic

                    if now_atomic >= prepare_epoch:
                        break

                    # Periodically re-sync NTP during long overnight countdowns
                    if time.monotonic() - last_ntp_resync >= PERIODIC_NTP_RESYNC_SECONDS:
                        await self._sync_clock_nonblocking()
                        last_ntp_resync = time.monotonic()
                        if self._cancelled:
                            break

                    await self._emit_tick({
                        "phase": "COUNTDOWN",
                        "seconds_remaining": time_left_to_start,
                        "target_epoch": target_epoch,
                        "current_atomic": now_atomic,
                        "clock_skew": self.clock.offset,
                        "engine": self.engine_type,
                    })

                    sleep_time = min(1.0, max(0.1, prepare_epoch - now_atomic))
                    if await self._interruptible_sleep(sleep_time):
                        break

                if self._cancelled:
                    return self.reservations

                # Re-sync clock right before preparing browser tabs
                await self._sync_clock_nonblocking()
                if self._cancelled:
                    return self.reservations

            # Pre-load browser tabs in parallel
            if hasattr(self.client, "prepare_reservations") and not self._cancelled:
                await self._emit_tick({
                    "phase": "PREPARING_BROWSER",
                    "seconds_remaining": max(0.0, start_epoch - self.clock.get_atomic_time()),
                    "target_epoch": target_epoch,
                    "current_atomic": self.clock.get_atomic_time(),
                    "clock_skew": self.clock.offset,
                    "engine": self.engine_type,
                })
                try:
                    res = self.client.prepare_reservations(self.reservations)
                    if inspect.isawaitable(res):
                        prep_ok = await res
                    else:
                        prep_ok = res
                    if prep_ok is False:
                        logger.warning(
                            "One or more browser tabs failed to pre-load; "
                            "missing tabs will be recovered automatically during polling."
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(
                        "Error during browser tab preparation: %s. Proceeding to polling loop with on-the-fly recovery.",
                        e,
                        exc_info=True,
                    )

            # High-precision approach to start_epoch (Exact Time T)
            if not is_immediate:
                last_armed_tick = 0.0
                while not self._cancelled:
                    now_atomic = self.clock.get_atomic_time()
                    time_to_start = start_epoch - now_atomic

                    if time_to_start <= 0.0:
                        break

                    # Throttle ARMED tick emissions to ~10 Hz while preserving 1ms precision wake
                    mono_now = time.monotonic()
                    if mono_now - last_armed_tick >= 0.1 or time_to_start <= 0.1:
                        last_armed_tick = mono_now
                        await self._emit_tick({
                            "phase": "ARMED",
                            "seconds_remaining": time_to_start,
                            "target_epoch": target_epoch,
                            "current_atomic": now_atomic,
                            "clock_skew": self.clock.offset,
                            "engine": self.engine_type,
                        })

                    if time_to_start > 0.05:
                        if await self._interruptible_sleep(min(0.05, time_to_start - 0.02)):
                            break
                    else:
                        if await self._interruptible_sleep(0.001):
                            break

            if self._cancelled:
                return self.reservations

            # 3. Stage 3: Active Parallel Polling Loop
            poll_start_atomic = self.clock.get_atomic_time()
            effective_stop_epoch = max(stop_epoch, poll_start_atomic + poll_window)
            if effective_stop_epoch > stop_epoch:
                logger.warning(
                    "Preparation completed at T+%.2fs; extending polling deadline to guarantee full %.1fs retry window.",
                    poll_start_atomic - target_epoch,
                    poll_window,
                )
            stop_epoch = effective_stop_epoch

            attempt_number = 0
            pending_reservations = [r for r in self.reservations if r.status != CheckInStatus.SUCCESS]

            for r in pending_reservations:
                r.status = CheckInStatus.POLLING

            logger.info("Triggering parallel polling loop for %s reservation(s)...", len(pending_reservations))

            while pending_reservations and not self._cancelled:
                attempt_number += 1
                tick_start_atomic = self.clock.get_atomic_time()

                if attempt_number > 1 and tick_start_atomic > stop_epoch:
                    logger.warning(
                        "Max polling window (%ss) reached without all reservations succeeding.",
                        self.schedule.max_poll_seconds,
                    )
                    if hasattr(self.client, "capture_failure_screenshots"):
                        try:
                            cap = self.client.capture_failure_screenshots(pending_reservations)
                            if inspect.isawaitable(cap):
                                await cap
                        except Exception as e:
                            logger.debug("Could not capture failure screenshots: %s", e)

                    for r in pending_reservations:
                        r.status = CheckInStatus.FAILED
                        if not r.last_message:
                            r.last_message = "Max polling duration reached without success."
                    break

                # PARALLEL DISPATCH: Submit all pending reservations concurrently
                try:
                    attempt_results: List[CheckInAttemptResult] = await self.client.attempt_checkin_all(
                        pending_reservations,
                        attempt_number,
                        target_epoch,
                        tick_start_atomic,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error("Unexpected error during attempt %s: %s", attempt_number, e, exc_info=True)
                    if await self._interruptible_sleep(min(1.0, max(0.2, poll_interval))):
                        break
                    continue

                # Process results in parallel
                newly_succeeded = []
                res_map = {r.id: r for r in pending_reservations}

                for attempt_res in attempt_results:
                    res = res_map.get(attempt_res.reservation_id)
                    if not res:
                        continue

                    res.last_message = attempt_res.message

                    if attempt_res.status == CheckInStatus.SUCCESS:
                        res.status = CheckInStatus.SUCCESS
                        res.boarding_passes = attempt_res.boarding_passes
                        res.checked_in_at = datetime.fromtimestamp(attempt_res.timestamp)
                        newly_succeeded.append(res)
                    elif attempt_res.status == CheckInStatus.TOO_EARLY:
                        res.status = CheckInStatus.TOO_EARLY
                    elif attempt_res.status == CheckInStatus.BLOCKED:
                        res.status = CheckInStatus.BLOCKED
                    elif attempt_res.status == CheckInStatus.ERROR:
                        res.status = CheckInStatus.ERROR
                    else:
                        res.status = CheckInStatus.FAILED

                    await self._emit_attempt_result(attempt_res, res)

                # Remove succeeded reservations
                for succ in newly_succeeded:
                    if succ in pending_reservations:
                        pending_reservations.remove(succ)

                if not pending_reservations:
                    logger.info("All reservations successfully checked in in parallel!")
                    break

                # Progress callback
                await self._emit_tick({
                    "phase": "POLLING",
                    "attempt": attempt_number,
                    "time_relative_to_t": tick_start_atomic - target_epoch,
                    "target_epoch": target_epoch,
                    "current_atomic": tick_start_atomic,
                    "pending_count": len(pending_reservations),
                    "engine": self.engine_type,
                })

                # Timing cadence: poll_interval or immediately after attempt finishes, if later
                now_after_attempt = self.clock.get_atomic_time()
                elapsed_in_attempt = now_after_attempt - tick_start_atomic
                sleep_needed = poll_interval - elapsed_in_attempt

                if sleep_needed > 0:
                    if await self._interruptible_sleep(sleep_needed):
                        break
                else:
                    logger.debug(
                        "Attempt %s took %.3fs (>= %ss). Proceeding immediately to next attempt.",
                        attempt_number,
                        elapsed_in_attempt,
                        poll_interval,
                    )
                    if await self._interruptible_sleep(0.001):
                        break

        finally:
            try:
                await asyncio.shield(self._safe_close_client())
            except asyncio.CancelledError:
                await self._safe_close_client()
            except Exception as e:
                logger.debug("Cleanup close error: %s", e)

        return self.reservations
