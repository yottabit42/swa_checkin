"""Playwright-based Async Stealth Browser Automation Client for Southwest Airlines Check-in."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

# Respect pre-configured PLAYWRIGHT_BROWSERS_PATH (e.g. /ms-playwright in Docker).
# Only fall back to workspace-local cache if unset and /ms-playwright is absent.
LOCAL_BROWSERS_DIR = Path(__file__).resolve().parent / ".playwright-browsers"
if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
    container_browsers_dir = Path("/ms-playwright")
    if container_browsers_dir.exists():
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(container_browsers_dir)
    else:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(LOCAL_BROWSERS_DIR)

from playwright.async_api import Browser, BrowserContext, Page, Response, async_playwright

from logger_setup import get_logger
from models import BoardingPassInfo, CheckInAttemptResult, CheckInStatus, Reservation

logger = get_logger("browser")

SWA_CHECKIN_PAGE_URL = "https://www.southwest.com/air/check-in/"
LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-infobars",
    "--window-size=1280,800",
]

COOKIE_BANNER_SELECTORS = [
    "#onetrust-accept-btn-handler",
    "#accept-recommended-btn-handler",
    "button:has-text('Dismiss')",
]

TOO_EARLY_PHRASES = [
    "check in is only allowed within 24 hours",
    "within 24 hours of departure",
    "you can check in 24 hours before departure",
    "it is too early to check in",
    "too early",
    "outside the check-in window",
    "not time to check in",
]

TOO_EARLY_API_CODES = {
    "ERROR__CHECKIN_TOO_EARLY",
    "400305041",
    "400518024",
}

BOT_BLOCK_API_CODES = {
    403050700,
    "403050700",
}

ScreenshotCallback = Callable[[str, bytes, str], Awaitable[None] | None]


def _mask_pnr(pnr: str) -> str:
    """Masks a confirmation number for safe logging (defense-in-depth with RedactingFilter)."""
    try:
        from app.crypto import mask_pnr

        return mask_pnr(pnr)
    except Exception:
        clean = (pnr or "").strip().upper()
        if len(clean) >= 4:
            return f"{clean[:2]}***{clean[-1]}"
        return "***"


def _positions_summary(boarding_passes: List[BoardingPassInfo]) -> str:
    """Returns a PII-free summary of boarding positions (no passenger names)."""
    positions = [bp.position_str for bp in boarding_passes if bp.position_str]
    return ", ".join(positions) if positions else "Confirmed"


def build_user_agent(browser_version: str) -> str:
    """Builds a User-Agent string matching the actual Chromium version and host OS.

    Mismatches between User-Agent (e.g. stale Chrome/124 macOS) and real Chromium
    Sec-CH-UA / Sec-CH-UA-Platform headers cause Akamai Bot Manager to reject
    Southwest check-in POSTs with HTTP 403 (code 403050700).
    """
    clean_version = (browser_version or "131.0.0.0").strip()
    sys_name = platform.system().lower()
    machine = platform.machine().lower()

    if sys_name == "darwin":
        os_token = "Macintosh; Intel Mac OS X 10_15_7"
    elif sys_name == "windows":
        os_token = "Windows NT 10.0; Win64; x64"
    else:
        arch = "aarch64" if machine in ("arm64", "aarch64") else "x86_64"
        os_token = f"X11; Linux {arch}"

    return (
        f"Mozilla/5.0 ({os_token}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{clean_version} Safari/537.36"
    )


def _is_path_writable(target_path: Path) -> bool:
    """Checks if target_path (or its nearest existing ancestor) is writable."""
    probe = target_path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return os.access(probe, os.W_OK)


def _install_chromium_sync() -> None:
    """Installs Playwright's Chromium binary into PLAYWRIGHT_BROWSERS_PATH when writable."""
    browsers_path = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", str(LOCAL_BROWSERS_DIR)))
    if not _is_path_writable(browsers_path):
        raise RuntimeError(
            f"Playwright Chromium binary is missing and PLAYWRIGHT_BROWSERS_PATH ({browsers_path}) "
            "is read-only; install browsers in the container image."
        )
    logger.warning(
        "Playwright Chromium binary missing; auto-installing into %s...",
        browsers_path,
    )
    env = os.environ.copy()
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers_path)
    result = subprocess.run(
        [sys.executable, "-m", "playwright", "install", "chromium"],
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Automatic 'playwright install chromium' failed (exit {result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    logger.info("Playwright Chromium binary installed successfully.")


def _is_missing_browser_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "executable doesn't exist" in msg or "playwright install" in msg


class PlaywrightSouthwestClient:
    """Automates desktop web check-in with parallel multi-tab execution using async Playwright."""

    def __init__(
        self,
        headless: bool = True,
        timeout_ms: int = 25000,
        allow_screenshots: bool = False,
        on_screenshot_callback: Optional[ScreenshotCallback] = None,
    ):
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.allow_screenshots = bool(allow_screenshots)
        self.on_screenshot_callback = on_screenshot_callback
        self.playwright = None
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.pages: Dict[str, Page] = {}  # reservation.id -> Page
        self._last_api_responses: Dict[str, Dict[str, Any]] = {}  # reservation.id -> latest check-in API resp
        self._rotation_lock = asyncio.Lock()
        self._context_rotations = 0
        self._max_context_rotations = 3
        self._last_rotation_time = 0.0
        self._pnr_fallback_index: Dict[str, int] = {}

    async def ensure_browser_ready(self, auto_install: bool = True, keep_open: bool = False) -> None:
        """Pre-flight check verifying Chromium launches cleanly before any countdown begins.

        When keep_open=True (target time is imminent), keeps the warmed browser alive so
        prepare_reservations() can reuse it without a costly teardown + relaunch cycle.
        """
        logger.info(
            "Running pre-flight browser check (PLAYWRIGHT_BROWSERS_PATH=%s, keep_open=%s)...",
            os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
            keep_open,
        )
        await self.start(auto_install=auto_install)
        if not keep_open:
            await self.close()
        logger.info("Pre-flight browser check passed.")

    async def _launch_browser(self, auto_install: bool = True) -> Browser:
        """Launches Chromium, preferring full Chromium (--headless=new) to avoid HeadlessChrome Client Hints."""
        launch_attempts = []
        if self.headless:
            # channel="chromium" uses the full Chromium binary with --headless=new,
            # which sends Sec-CH-UA: "Chromium" instead of "HeadlessChrome".
            launch_attempts.append({"headless": True, "channel": "chromium", "args": LAUNCH_ARGS})
        launch_attempts.append({"headless": self.headless, "args": LAUNCH_ARGS})

        last_exc: Optional[Exception] = None
        installed_once = False
        browsers_path = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", str(LOCAL_BROWSERS_DIR)))
        can_auto_install = auto_install and _is_path_writable(browsers_path)

        for kwargs in launch_attempts:
            try:
                return await self.playwright.chromium.launch(**kwargs)
            except Exception as e:
                if can_auto_install and not installed_once and _is_missing_browser_error(e):
                    installed_once = True
                    await asyncio.to_thread(_install_chromium_sync)
                    try:
                        return await self.playwright.chromium.launch(**kwargs)
                    except Exception as retry_err:
                        last_exc = retry_err
                        if kwargs.get("channel") == "chromium":
                            logger.warning(
                                "Full Chromium channel launch failed after install (%s); "
                                "falling back to default Playwright Chromium...",
                                retry_err,
                            )
                            continue
                        raise
                last_exc = e
                if kwargs.get("channel") == "chromium":
                    logger.warning(
                        "Full Chromium channel launch unavailable (%s); "
                        "falling back to default Playwright Chromium...",
                        e,
                    )
                    continue
                raise

        if last_exc:
            raise last_exc
        raise RuntimeError("Failed to launch Playwright Chromium browser.")

    async def _create_context(self) -> BrowserContext:
        """Creates a BrowserContext whose User-Agent matches the running Chromium version & OS."""
        browser_version = self.browser.version if self.browser else ""
        user_agent = build_user_agent(browser_version)
        logger.info("Creating stealth browser context (Chromium %s, UA: %s)", browser_version, user_agent)
        return await self.browser.new_context(
            user_agent=user_agent,
            viewport={"width": 1280, "height": 800},
            locale="en-US",
            timezone_id="America/Chicago",
        )

    async def start(self, auto_install: bool = True):
        """Initializes the Playwright Chromium instance with stealth flags."""
        if self.browser and self.context:
            return

        logger.info("Launching Async Playwright Chromium (headless=%s)...", self.headless)
        try:
            if not self.playwright:
                self.playwright = await async_playwright().start()
            if not self.browser:
                self.browser = await self._launch_browser(auto_install=auto_install)
            if not self.context:
                self.context = await self._create_context()
            logger.info("Playwright browser instance initialized successfully.")
        except Exception:
            await self.close()
            raise

    async def _rotate_context(self) -> bool:
        """Rotates to a fresh BrowserContext (clearing cookies/Akamai sensor state) on bot blocks."""
        async with self._rotation_lock:
            now = time.monotonic()
            # Deduplicate concurrent rotation requests triggered on the same poll tick
            if now - self._last_rotation_time < 2.0:
                return True
            if self._context_rotations >= self._max_context_rotations:
                logger.warning(
                    "Reached max browser context rotations (%s); skipping further rotation.",
                    self._max_context_rotations,
                )
                return False

            self._context_rotations += 1
            self._last_rotation_time = now
            logger.warning(
                "Rotating browser context to recover from bot-block/403 (rotation %s/%s)...",
                self._context_rotations,
                self._max_context_rotations,
            )

            for page in list(self.pages.values()):
                if not page.is_closed():
                    try:
                        await page.close()
                    except Exception:
                        pass
            self.pages.clear()
            self._last_api_responses.clear()

            if self.context:
                try:
                    await self.context.close()
                except Exception:
                    pass
                self.context = None

            if not self.browser:
                await self.start()
            else:
                self.context = await self._create_context()
            return True

    def _attach_api_listener(self, res_id: str, pnr: str, page: Page) -> None:
        """Records Southwest check-in API responses so 403/403050700 and error codes are logged & acted on."""
        masked = _mask_pnr(pnr)

        async def _on_response(response: Response):
            url = response.url
            if "/api/air-checkin/" not in url:
                return
            status = response.status
            # Ignore benign metadata calls unless they themselves fail
            if "uimetadata" in url.lower() and status < 400:
                return

            body_text = ""
            parsed: Dict[str, Any] = {}
            try:
                body_text = await response.text()
                parsed = json.loads(body_text) if body_text else {}
            except Exception:
                pass

            form_error_codes: List[str] = []
            notifications = parsed.get("notifications") if isinstance(parsed, dict) else None
            if isinstance(notifications, dict):
                for err in (notifications.get("formErrors") or []):
                    if isinstance(err, dict):
                        if err.get("code"):
                            form_error_codes.append(str(err["code"]))
                        if err.get("trackingCode"):
                            form_error_codes.append(str(err["trackingCode"]))

            record = {
                "status": status,
                "url": url,
                "code": parsed.get("code") if isinstance(parsed, dict) else None,
                "form_error_codes": form_error_codes,
                "body": body_text[:500],
            }
            self._last_api_responses[res_id] = record
            if status >= 400:
                logger.warning(
                    "SWA API error for res %s (%s): HTTP %s | code=%s | errors=%s",
                    res_id,
                    masked,
                    status,
                    record["code"],
                    form_error_codes,
                )
            else:
                logger.debug(
                    "SWA API response for res %s (%s): HTTP %s (%s)",
                    res_id,
                    masked,
                    status,
                    url.split("/")[-1],
                )

        page.on("response", _on_response)

    async def _dismiss_cookie_banners(self, page: Page, res_id: str) -> None:
        """Dismisses OneTrust or Southwest cookie popups that can overlay submit buttons."""
        for selector in COOKIE_BANNER_SELECTORS:
            try:
                btn = await page.query_selector(selector)
                if btn and await btn.is_visible():
                    await btn.click(timeout=1000)
                    logger.debug("Dismissed cookie banner (%s) for res %s.", selector, res_id)
            except Exception:
                pass

    async def _prepare_single_reservation(self, res: Reservation, max_attempts: int = 3) -> bool:
        """Opens a tab and pre-fills form fields for a single reservation with automatic retries."""
        pnr = res.confirmation_number
        masked = _mask_pnr(pnr)
        await self.start()

        # Close any stale existing tab for this reservation id
        existing = self.pages.pop(res.id, None)
        if existing and not existing.is_closed():
            try:
                await existing.close()
            except Exception:
                pass

        for attempt in range(1, max_attempts + 1):
            page: Optional[Page] = None
            try:
                logger.info(
                    "Opening tab and navigating to %s for res %s (%s) (prep attempt %s/%s)",
                    SWA_CHECKIN_PAGE_URL,
                    res.id,
                    masked,
                    attempt,
                    max_attempts,
                )
                page = await self.context.new_page()

                # Anti-detection stealth overrides
                await page.add_init_script("""
                    delete Object.getPrototypeOf(navigator).webdriver;
                    window.chrome = { runtime: {} };
                    Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
                """)
                self._attach_api_listener(res.id, pnr, page)

                # Wait for domcontentloaded instead of full 'load' so slow third-party ads/trackers
                # cannot cause 25s navigation timeouts while the check-in form is already ready.
                response = await page.goto(
                    SWA_CHECKIN_PAGE_URL,
                    wait_until="domcontentloaded",
                    timeout=self.timeout_ms,
                )
                status_code = response.status if response else "Unknown"
                logger.info("Loaded check-in page (HTTP %s) for res %s (%s)", status_code, res.id, masked)

                # Wait for form input fields to render and be visible
                await page.wait_for_selector("#confirmationNumber", state="visible", timeout=self.timeout_ms)

                # Dismiss cookie consent dialog if present
                await self._dismiss_cookie_banners(page, res.id)

                # Pre-fill form fields
                await page.fill("#confirmationNumber", res.confirmation_number)
                await page.fill("#passengerFirstName", res.passenger.first_name)
                await page.fill("#passengerLastName", res.passenger.last_name)

                logger.info(
                    "Pre-filled form for res %s (%s). Armed and ready for parallel submit.",
                    res.id,
                    masked,
                )
                self.pages[res.id] = page
                return True

            except Exception as e:
                logger.error(
                    "Failed to prepare browser tab for res %s (%s) (attempt %s/%s): %s",
                    res.id,
                    masked,
                    attempt,
                    max_attempts,
                    e,
                )
                if page and not page.is_closed():
                    if attempt == max_attempts:
                        await self._capture_debug_screenshot_async(res.id, pnr, "prepare_failed", page=page)
                    try:
                        await page.close()
                    except Exception:
                        pass

                if attempt < max_attempts:
                    await asyncio.sleep(min(2.0, 0.75 * attempt))

        return False

    @staticmethod
    def _group_by_pnr(reservations: List[Reservation]) -> Dict[str, List[Reservation]]:
        """Groups reservations sharing the same confirmation number while preserving order."""
        groups: Dict[str, List[Reservation]] = {}
        for r in reservations:
            groups.setdefault(r.confirmation_number, []).append(r)
        return groups

    async def prepare_reservations(self, reservations: List[Reservation]) -> bool:
        """Pre-loads check-in pages and pre-fills forms for all unique PNRs IN PARALLEL."""
        await self.start()
        pnr_groups = self._group_by_pnr(reservations)
        representatives = [group[0] for group in pnr_groups.values()]
        if len(representatives) < len(reservations):
            logger.info(
                "Deduplicated %s passenger entries into %s unique PNR tab(s).",
                len(reservations),
                len(representatives),
            )
        logger.info("Pre-loading %s reservation tab(s) in parallel...", len(representatives))
        results = await asyncio.gather(*(self._prepare_single_reservation(r) for r in representatives))
        return all(results)

    async def _is_on_review_page(self, page: Page, current_url: str) -> bool:
        """Accurately determines whether the tab is on Step 2 (Review) vs Step 1 (Retrieve) or Confirmation."""
        url_lower = (current_url or "").lower()
        if "confirmation" in url_lower:
            return False
        if "review" in url_lower:
            return True

        # Step 2 specific selector
        specific_review_btn = await page.query_selector(".air-check-in-review-results--check-in-button")
        if specific_review_btn is not None:
            return True

        # If the Step 1 confirmation number input is visible/present, we are definitely NOT on Review
        if await page.query_selector("#confirmationNumber") is not None:
            return False

        # Fallback: no confirmationNumber input, not on confirmation URL, and a Check in submit button exists
        generic_review_btn = await page.query_selector("button.submit-button, button:has-text('Check in')")
        return generic_review_btn is not None

    def _is_bot_block_response(self, page_text: str, api_resp: Optional[Dict[str, Any]]) -> bool:
        """Detects Akamai / WAF bot blocks from either page text or intercepted check-in API responses."""
        if "Access Denied" in page_text or "You don't have permission to access" in page_text:
            return True
        if api_resp:
            status = api_resp.get("status")
            code = api_resp.get("code")
            if status in (403, 429) or code in BOT_BLOCK_API_CODES:
                return True
        return False

    async def _ensure_step1_form_filled(
        self, page: Page, reservation: Reservation, attempt_num: int, timing_str: str
    ) -> None:
        """Verifies Step 1 form fields are populated before submitting and toggles compound surname spacing."""
        pnr = reservation.confirmation_number
        masked = _mask_pnr(pnr)
        try:
            if await page.query_selector("#confirmationNumber"):
                cur_pnr = (await page.input_value("#confirmationNumber")).strip().upper()
                if cur_pnr != pnr:
                    await page.fill("#confirmationNumber", pnr, timeout=1200)
            if await page.query_selector("#passengerFirstName"):
                cur_first = (await page.input_value("#passengerFirstName")).strip().upper()
                if cur_first != reservation.passenger.first_name:
                    await page.fill("#passengerFirstName", reservation.passenger.first_name, timeout=1200)
            if await page.query_selector("#passengerLastName"):
                last_name_input = reservation.passenger.last_name
                if " " in last_name_input:
                    chosen_last = last_name_input.replace(" ", "") if attempt_num % 2 == 0 else last_name_input
                    await page.fill("#passengerLastName", chosen_last, timeout=1200)
                    logger.debug(
                        "[%s] Toggled compound surname spacing variant (attempt %s) for res %s (%s)",
                        timing_str,
                        attempt_num,
                        reservation.id,
                        masked,
                    )
                else:
                    cur_last = (await page.input_value("#passengerLastName")).strip().upper()
                    if cur_last != last_name_input:
                        await page.fill("#passengerLastName", last_name_input, timeout=1200)
        except Exception as e:
            logger.debug("[%s] Form verification warning for res %s (%s): %s", timing_str, reservation.id, masked, e)

    async def attempt_checkin_single(
        self, reservation: Reservation, attempt_num: int, target_epoch: float, current_epoch: float
    ) -> CheckInAttemptResult:
        """Executes a check-in submit click for a single reservation tab, handling the 2-step SWA flow."""
        diff_from_t = current_epoch - target_epoch
        timing_str = f"T{diff_from_t:+.2f}s"
        pnr = reservation.confirmation_number
        masked = _mask_pnr(pnr)

        page = self.pages.get(reservation.id)
        if not page or page.is_closed():
            logger.warning(
                "[%s] Browser tab for res %s (%s) is missing or closed; attempting on-the-fly re-preparation...",
                timing_str,
                reservation.id,
                masked,
            )
            reprepared = await self._prepare_single_reservation(reservation, max_attempts=2)
            page = self.pages.get(reservation.id) if reprepared else None
            if not page or page.is_closed():
                logger.error("[%s] Could not recover browser tab for res %s (%s).", timing_str, reservation.id, masked)
                return CheckInAttemptResult(
                    timestamp=current_epoch,
                    attempt_number=attempt_num,
                    reservation_id=reservation.id,
                    status=CheckInStatus.ERROR,
                    message=f"[{timing_str}] Browser tab unavailable after recovery attempt.",
                )

        try:
            current_url = page.url

            # 1. Quick check: Is this tab ALREADY on the confirmation page?
            if "confirmation" in current_url.lower():
                boarding_passes = await self._extract_boarding_passes_from_dom_async(page, reservation)
                pos_summary = _positions_summary(boarding_passes)
                await self._capture_debug_screenshot_async(
                    reservation.id, pnr, "success_boarding_pass", page=page
                )
                logger.info(
                    "[%s] Check-in ALREADY CONFIRMED for res %s (%s)! Boarding: %s",
                    timing_str,
                    reservation.id,
                    masked,
                    pos_summary,
                )
                return CheckInAttemptResult(
                    timestamp=current_epoch,
                    attempt_number=attempt_num,
                    reservation_id=reservation.id,
                    status=CheckInStatus.SUCCESS,
                    message=f"[{timing_str}] Check-in SUCCESS! Boarding: {pos_summary}",
                    boarding_passes=boarding_passes,
                    raw_response_code=200,
                )

            # Clear previous attempt's intercepted API response before triggering a new click
            self._last_api_responses.pop(reservation.id, None)

            # 2. Check if page is genuinely on the Review Step (Step 2 of Southwest flow)
            is_on_review = await self._is_on_review_page(page, current_url)

            if is_on_review:
                await self._dismiss_cookie_banners(page, reservation.id)
                review_btn = await page.query_selector(
                    ".air-check-in-review-results--check-in-button, button.submit-button, button:has-text('Check in')"
                )
                logger.info(
                    "[%s] Tab for res %s (%s) is on Review page. Clicking Step 2 'Check in' button...",
                    timing_str,
                    reservation.id,
                    masked,
                )
                if review_btn:
                    try:
                        await review_btn.click(timeout=3000)
                    except Exception:
                        await page.keyboard.press("Enter")
                else:
                    await page.keyboard.press("Enter")

                try:
                    await page.wait_for_url("**/confirmation.html*", timeout=6000)
                except Exception:
                    await page.wait_for_timeout(1000)

                current_url = page.url

            else:
                # 3. Retrieve Step (Step 1 of Southwest flow)
                await self._dismiss_cookie_banners(page, reservation.id)
                await self._ensure_step1_form_filled(page, reservation, attempt_num, timing_str)

                logger.info(
                    "[%s] Submitting Check-In form in parallel for res %s (%s) (Attempt %s)...",
                    timing_str,
                    reservation.id,
                    masked,
                    attempt_num,
                )

                submit_btn = await page.query_selector("#form-mixin--submit-button")
                if submit_btn:
                    try:
                        await submit_btn.click(timeout=1500)
                    except Exception:
                        await page.keyboard.press("Enter")
                else:
                    await page.keyboard.press("Enter")

                # Wait for URL transition to review.html or confirmation.html
                try:
                    await page.wait_for_url(
                        lambda u: "review" in u.lower() or "confirmation" in u.lower(),
                        timeout=3500,
                    )
                except Exception:
                    await page.wait_for_timeout(600)

                current_url = page.url
                logger.debug("[%s] Post-retrieve URL for res %s (%s): %s", timing_str, reservation.id, masked, current_url)

                # If retrieved into Review page, immediately click the Step 2 "Check in" button
                if "review" in current_url.lower():
                    logger.info(
                        "[%s] Reached Review page for res %s (%s)! Clicking Step 2 'Check in' button...",
                        timing_str,
                        reservation.id,
                        masked,
                    )
                    await self._dismiss_cookie_banners(page, reservation.id)
                    try:
                        step2_btn = await page.wait_for_selector(
                            ".air-check-in-review-results--check-in-button, button.submit-button, button:has-text('Check in')",
                            timeout=3000,
                        )
                        if step2_btn:
                            await step2_btn.click(timeout=3000)
                            try:
                                await page.wait_for_url("**/confirmation.html*", timeout=6000)
                            except Exception:
                                await page.wait_for_timeout(1000)
                    except Exception as e:
                        logger.warning("[%s] Step 2 review click encountered: %s", timing_str, e)

                    current_url = page.url

            # 4. Check for Access Denied / 403 / 403050700 Bot Block
            page_text = await page.inner_text("body")
            last_api = self._last_api_responses.get(reservation.id)
            if self._is_bot_block_response(page_text, last_api):
                api_status = last_api.get("status") if last_api else 403
                api_code = last_api.get("code") if last_api else None
                await self._capture_debug_screenshot_async(
                    reservation.id, pnr, "bot_block", page=page
                )
                logger.warning(
                    "[%s] Bot defense block detected for res %s (%s) (HTTP %s, code=%s).",
                    timing_str,
                    reservation.id,
                    masked,
                    api_status,
                    api_code,
                )
                await self._rotate_context()
                return CheckInAttemptResult(
                    timestamp=current_epoch,
                    attempt_number=attempt_num,
                    reservation_id=reservation.id,
                    status=CheckInStatus.BLOCKED,
                    message=(
                        f"[{timing_str}] Bot defense detected (HTTP {api_status}"
                        f"{f', code {api_code}' if api_code else ''}); rotating browser session..."
                    ),
                    raw_response_code=api_status or 403,
                )

            # 5. Check for Check-in Confirmation / Success
            is_confirmation_page = (
                "confirmation" in current_url.lower()
                or "you're checked in" in page_text.lower()
                or (
                    await page.query_selector(
                        ".air-check-in-confirmation-results, .boarding-pass-information, .passenger-boarding-info"
                    )
                )
                is not None
            )

            if is_confirmation_page:
                boarding_passes = await self._extract_boarding_passes_from_dom_async(page, reservation)
                pos_summary = _positions_summary(boarding_passes)
                await self._capture_debug_screenshot_async(
                    reservation.id, pnr, "success_boarding_pass", page=page
                )
                logger.info(
                    "[%s] Parallel Check-in SUCCESS for res %s (%s)! Boarding: %s",
                    timing_str,
                    reservation.id,
                    masked,
                    pos_summary,
                )
                return CheckInAttemptResult(
                    timestamp=current_epoch,
                    attempt_number=attempt_num,
                    reservation_id=reservation.id,
                    status=CheckInStatus.SUCCESS,
                    message=f"[{timing_str}] Check-in SUCCESS! Boarding: {pos_summary}",
                    boarding_passes=boarding_passes,
                    raw_response_code=200,
                )

            # If still on Review page (e.g. click still processing), retry on next poll tick
            if "review" in current_url.lower():
                return CheckInAttemptResult(
                    timestamp=current_epoch,
                    attempt_number=attempt_num,
                    reservation_id=reservation.id,
                    status=CheckInStatus.TOO_EARLY,
                    message=f"[{timing_str}] On Review page, submitting final check-in...",
                    raw_response_code=200,
                )

            # 6. Check for Errors & Banner Messages on retrieval page
            error_elements = await page.query_selector_all(
                '[class*="error"], [class*="alert"], [role="alert"], .form-mixin--error-message'
            )
            error_messages: List[str] = []
            seen_errors = set()
            for el in error_elements:
                txt = (await el.inner_text()).strip()
                if txt and txt not in seen_errors:
                    seen_errors.add(txt)
                    error_messages.append(txt)
            full_error_text = " | ".join(error_messages)
            api_error_codes = set((last_api or {}).get("form_error_codes") or [])
            api_status = (last_api or {}).get("status")

            logger.info(
                "[%s] SWA Page response for res %s (%s) (API HTTP %s, codes=%s): %s",
                timing_str,
                reservation.id,
                masked,
                api_status,
                sorted(api_error_codes),
                full_error_text[:600],
            )

            is_not_found = (
                "ERROR__RESERVATION_NOT_FOUND" in api_error_codes
                or "unable to retrieve your reservation" in full_error_text.lower()
            )
            is_outside_24h = (
                bool(api_error_codes & TOO_EARLY_API_CODES)
                or (
                    not is_not_found
                    and any(phrase in full_error_text.lower() for phrase in TOO_EARLY_PHRASES)
                )
            )

            if is_outside_24h:
                if attempt_num == 1:
                    await self._capture_debug_screenshot_async(
                        reservation.id, pnr, "outside_24h_window", page=page
                    )

                return CheckInAttemptResult(
                    timestamp=current_epoch,
                    attempt_number=attempt_num,
                    reservation_id=reservation.id,
                    status=CheckInStatus.TOO_EARLY,
                    message=f"[{timing_str}] Flight outside 24h window (Too early). Retrying...",
                    raw_response_code=api_status or 400,
                )

            if is_not_found:
                if attempt_num <= 2:
                    await self._capture_debug_screenshot_async(
                        reservation.id, pnr, "unable_to_retrieve", page=page
                    )
                return CheckInAttemptResult(
                    timestamp=current_epoch,
                    attempt_number=attempt_num,
                    reservation_id=reservation.id,
                    status=CheckInStatus.FAILED,
                    message=f"[{timing_str}] SWA: Unable to retrieve reservation. Verify PNR & name.",
                    raw_response_code=api_status or 404,
                )

            # Fallback retry
            return CheckInAttemptResult(
                timestamp=current_epoch,
                attempt_number=attempt_num,
                reservation_id=reservation.id,
                status=CheckInStatus.TOO_EARLY,
                message=f"[{timing_str}] Awaiting response (Attempt {attempt_num})...",
                raw_response_code=api_status or 400,
            )

        except Exception as e:
            logger.error(
                "[%s] Error during parallel checkin attempt for res %s (%s): %s",
                timing_str,
                reservation.id,
                masked,
                e,
                exc_info=True,
            )
            return CheckInAttemptResult(
                timestamp=current_epoch,
                attempt_number=attempt_num,
                reservation_id=reservation.id,
                status=CheckInStatus.ERROR,
                message=f"[{timing_str}] Browser execution error: {str(e)[:80]}",
            )

    async def _attempt_pnr_group(
        self,
        pnr: str,
        group: List[Reservation],
        attempt_num: int,
        target_epoch: float,
        current_epoch: float,
    ) -> List[CheckInAttemptResult]:
        """Submits once for a unique PNR and propagates results (including individual seats) to all passengers on that PNR."""
        masked = _mask_pnr(pnr)
        idx = self._pnr_fallback_index.get(pnr, 0) % len(group)
        primary = group[idx]
        siblings = [r for r in group if r.id != primary.id]

        primary_result = await self.attempt_checkin_single(primary, attempt_num, target_epoch, current_epoch)
        results = [primary_result]

        if not siblings:
            return results

        # If primary failed to retrieve reservation (e.g. name mismatch on passenger 1), rotate to next sibling next tick
        if primary_result.status == CheckInStatus.FAILED and len(group) > 1:
            next_idx = (idx + 1) % len(group)
            self._pnr_fallback_index[pnr] = next_idx
            logger.info(
                "Shared PNR %s failed with res %s; will try res %s on next attempt.",
                masked,
                primary.id,
                group[next_idx].id,
            )

        page = self.pages.get(primary.id)
        for sibling in siblings:
            if primary_result.status == CheckInStatus.SUCCESS:
                if page and not page.is_closed():
                    sib_passes = await self._extract_boarding_passes_from_dom_async(page, sibling)
                else:
                    sib_passes = [
                        BoardingPassInfo(
                            passenger_name=sibling.passenger.full_name,
                            boarding_group="Confirmed",
                            boarding_position="",
                        )
                    ]
                pos_summary = _positions_summary(sib_passes)
                results.append(
                    CheckInAttemptResult(
                        timestamp=primary_result.timestamp,
                        attempt_number=attempt_num,
                        reservation_id=sibling.id,
                        status=CheckInStatus.SUCCESS,
                        message=f"Shared PNR {masked} Check-in SUCCESS! Boarding: {pos_summary}",
                        boarding_passes=sib_passes,
                        raw_response_code=primary_result.raw_response_code,
                    )
                )
            else:
                results.append(
                    CheckInAttemptResult(
                        timestamp=primary_result.timestamp,
                        attempt_number=attempt_num,
                        reservation_id=sibling.id,
                        status=primary_result.status,
                        message=primary_result.message,
                        raw_response_code=primary_result.raw_response_code,
                    )
                )

        return results

    async def attempt_checkin_all(
        self, reservations: List[Reservation], attempt_num: int, target_epoch: float, current_epoch: float
    ) -> List[CheckInAttemptResult]:
        """Dispatches check-in submit clicks across all unique PNR tabs concurrently in parallel."""
        pnr_groups = self._group_by_pnr(reservations)
        grouped_results = await asyncio.gather(*(
            self._attempt_pnr_group(pnr, group, attempt_num, target_epoch, current_epoch)
            for pnr, group in pnr_groups.items()
        ))
        flat_results: List[CheckInAttemptResult] = []
        for group_res in grouped_results:
            flat_results.extend(group_res)
        return flat_results

    @staticmethod
    def _extract_passenger_slice(text: str, reservation: Reservation) -> Optional[str]:
        """Finds the text segment belonging to a specific passenger on multi-passenger confirmation pages."""
        first = re.escape(reservation.passenger.first_name.strip())
        last_parts = [re.escape(part) for part in reservation.passenger.last_name.strip().split() if part]
        if not first or not last_parts:
            return None

        # Match "Crystal Lee Mc Donald", "Jacob M Mc Donald", "Jacob McDonald", etc.
        last_pattern = r"\s*".join(last_parts)
        name_regex = re.compile(
            rf"{first}(?:\s+[A-Za-z'\-]+){{0,2}}\s+{last_pattern}",
            re.IGNORECASE,
        )
        match = name_regex.search(text)
        if not match:
            return None

        start_idx = match.end()
        tail = text[start_idx:start_idx + 260]

        # Stop before FLIGHT # or the next passenger block
        stop_match = re.search(r"\bFLIGHT\s*#|\bBefore you go\b", tail, re.IGNORECASE)
        if stop_match:
            tail = tail[:stop_match.start()]
        return tail

    @staticmethod
    def _parse_group_and_seat(segment: str) -> tuple[Optional[str], Optional[str]]:
        """Parses modern or legacy boarding group & seat/position from a text segment."""
        # 1. Explicit labeled modern/legacy format ("Boarding group 3 ... Seat 12F" or "Boarding Group: A ... Position: 24")
        group_match = re.search(r"boarding\s+group\s*[:\n]?\s*([0-9]+|[ABC])\b", segment, re.IGNORECASE)
        seat_match = re.search(
            r"(?:seat|position)\s*[:\n]?\s*([0-9]{1,2}[A-F]\b|[0-5]?[0-9]\b|60\b)",
            segment,
            re.IGNORECASE,
        )
        if group_match or seat_match:
            return (
                group_match.group(1).upper() if group_match else None,
                seat_match.group(1).upper() if seat_match else None,
            )

        # 2. Tabular/columnar per-passenger lines (e.g. "RR# 142188476\n8\n26B\nMiddle")
        cleaned = re.sub(r"RR#\s*[A-Z0-9]+", "", segment, flags=re.IGNORECASE)
        col_match = re.search(
            r"(?:^|\n)\s*([1-9]|[ABC])\s+(?:(?:\n\s*)?)([0-9]{1,2}[A-F])\b",
            cleaned,
            re.IGNORECASE,
        )
        if col_match:
            return col_match.group(1).upper(), col_match.group(2).upper()

        # 3. Traditional compact format (e.g. A24, B15, C05)
        trad_match = re.search(r"\b([ABC])\s*[-–]?\s*([0-5]?[0-9]|60)\b", cleaned)
        if trad_match:
            return trad_match.group(1).upper(), trad_match.group(2)

        return None, None

    async def _extract_boarding_passes_from_dom_async(self, page: Page, reservation: Reservation) -> List[BoardingPassInfo]:
        """Extracts boarding group and position from the rendered confirmation page."""
        passes: List[BoardingPassInfo] = []
        try:
            text = await page.inner_text("body")

            # 1. Passenger-specific extraction (accurate for multi-passenger shared PNRs)
            passenger_slice = self._extract_passenger_slice(text, reservation)
            if passenger_slice:
                grp, pos = self._parse_group_and_seat(passenger_slice)
                if grp or pos:
                    passes.append(
                        BoardingPassInfo(
                            passenger_name=reservation.passenger.full_name,
                            boarding_group=grp or "Confirmed",
                            boarding_position=pos or "",
                        )
                    )
                    return passes

            # 2. Full-page fallback: Traditional Southwest compact format (e.g. A24, B15, C05)
            trad_matches = re.findall(r"\b([ABC])\s*[-–]?\s*([0-5]?[0-9]|60)\b", text)
            if trad_matches:
                for grp, pos in trad_matches:
                    passes.append(
                        BoardingPassInfo(
                            passenger_name=reservation.passenger.full_name,
                            boarding_group=grp,
                            boarding_position=pos,
                        )
                    )
                return passes

            # 3. Full-page fallback: Modern labeled or columnar format
            grp, pos = self._parse_group_and_seat(text)
            if not grp and not pos:
                col_match = re.search(
                    r"BOARDING GROUP\s+SEAT[\s\S]*?\n\s*([0-9]+|[ABC])\s+([0-9]{1,2}[A-F])",
                    text,
                    re.IGNORECASE,
                )
                if col_match:
                    grp, pos = col_match.group(1), col_match.group(2)

            passes.append(
                BoardingPassInfo(
                    passenger_name=reservation.passenger.full_name,
                    boarding_group=grp or "Confirmed",
                    boarding_position=pos or "",
                )
            )
        except Exception as e:
            logger.error("Error parsing boarding pass from DOM for res %s: %s", reservation.id, e)
            passes.append(
                BoardingPassInfo(
                    passenger_name=reservation.passenger.full_name,
                    boarding_group="Confirmed",
                    boarding_position="",
                )
            )

        return passes

    async def capture_failure_screenshots(self, reservations: List[Reservation]) -> None:
        """Captures encrypted diagnostic screenshots (if enabled) when polling ends without success."""
        if not self.allow_screenshots or not self.on_screenshot_callback:
            return
        seen_pages = set()
        for res in reservations:
            page = self.pages.get(res.id)
            if page and not page.is_closed() and id(page) not in seen_pages:
                seen_pages.add(id(page))
                await self._capture_debug_screenshot_async(res.id, res.confirmation_number, "timeout_failure", page=page)

    async def _capture_debug_screenshot_async(
        self, res_id: str, pnr: str, prefix: str, page: Optional[Page] = None
    ) -> str:
        """Captures an in-memory PNG screenshot and passes it to on_screenshot_callback when enabled.

        Plaintext screenshots are NEVER written to disk.
        """
        if not self.allow_screenshots:
            return ""
        if not self.on_screenshot_callback:
            logger.debug("Screenshots enabled but no encrypted callback configured; skipping capture.")
            return ""

        target_page = page or self.pages.get(res_id)
        if not target_page or target_page.is_closed():
            return ""

        try:
            png_bytes = await target_page.screenshot(full_page=True)
            if not png_bytes:
                return ""
            cb_result = self.on_screenshot_callback(res_id, png_bytes, prefix)
            if inspect.isawaitable(cb_result):
                await cb_result
            logger.info("Captured encrypted diagnostic screenshot (%s) for res %s", prefix, res_id)
            return prefix
        except Exception as e:
            logger.error("Failed to capture encrypted screenshot (%s) for res %s: %s", prefix, res_id, e)
            return ""

    async def close(self):
        """Closes all browser pages, context, and the Playwright engine."""
        try:
            for page in list(self.pages.values()):
                if not page.is_closed():
                    try:
                        await page.close()
                    except Exception:
                        pass
            self.pages.clear()
            self._last_api_responses.clear()

            if self.context:
                try:
                    await self.context.close()
                finally:
                    self.context = None
            if self.browser:
                try:
                    await self.browser.close()
                finally:
                    self.browser = None
            if self.playwright:
                try:
                    await self.playwright.stop()
                finally:
                    self.playwright = None
            logger.info("Playwright browser session closed cleanly.")
        except Exception as e:
            logger.error("Error during browser teardown: %s", e)
