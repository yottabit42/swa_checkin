"""Engine, multi-trip scheduler, persistence across reboot, dry-run, SSE, encrypted screenshots, and Southwest client unit tests."""

from __future__ import annotations

import asyncio
import json
import platform
import stat
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from app.auth import hash_password
from app.config import Settings
from app.main import create_app
from logger_setup import read_recent_logs, setup_diagnostic_logging
from models import (
    BoardingPassInfo,
    CheckInAttemptResult,
    CheckInSchedule,
    CheckInStatus,
    Passenger,
    Reservation,
)
from ntp_sync import NTPClockSynchronizer
from scheduler import PREPARE_LEAD_SECONDS, CheckInScheduler
from swa_browser import PlaywrightSouthwestClient, build_user_agent

TEST_PASSWORD = "EngineTestPassword!2026"
TEST_ENC_PASSWORD = "EngineVaultEncryptionPassphrase!2026"


def _make_settings(tmp_path: Path, *, allow_debug_screenshots: bool = False) -> Settings:
    return Settings(
        app_password_hash=hash_password(TEST_PASSWORD),
        data_encryption_password=TEST_ENC_PASSWORD,
        data_dir=tmp_path,
        cookie_secure=False,
        allow_debug_screenshots=allow_debug_screenshots,
        public_origin="http://testserver",
    )


def _login(client: TestClient) -> str:
    r = client.post(
        "/login",
        json={"password": TEST_PASSWORD},
        headers={"Accept": "application/json"},
    )
    assert r.status_code == 200
    return r.json()["csrf_token"]


# ===========================================================================
# 1. Multi-Trip CRUD, Re-Arming, Cancellation, Concurrent Trips & Reboot Persistence
# ===========================================================================


def test_multitrip_crud_concurrent_and_persistence_across_restart(tmp_path: Path):
    data_dir = tmp_path / "data"
    settings1 = _make_settings(data_dir)
    app1 = create_app(settings1)

    tz = ZoneInfo("America/Chicago")
    t1_str = (datetime.now(tz) + timedelta(hours=12)).strftime("%Y-%m-%d %H:%M:%S")
    t2_str = (datetime.now(tz) + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")

    with TestClient(app1) as client:
        csrf = _login(client)
        headers = {"X-CSRF-Token": csrf}

        # Create 2 concurrent trips
        r1 = client.post(
            "/api/trips",
            json={
                "label": "Trip One Outbound",
                "checkin_time_str": t1_str,
                "timezone": "America/Chicago",
                "engine_type": "mock",
                "reservations": [
                    {"confirmation_number": "TRP111", "first_name": "Alice", "last_name": "Smith"}
                ],
            },
            headers=headers,
        )
        assert r1.status_code == 201
        trip1 = r1.json()

        r2 = client.post(
            "/api/trips",
            json={
                "label": "Trip Two Return",
                "checkin_time_str": t2_str,
                "timezone": "America/Chicago",
                "engine_type": "mock",
                "reservations": [
                    {"confirmation_number": "TRP222", "first_name": "Bob", "last_name": "Jones"}
                ],
            },
            headers=headers,
        )
        assert r2.status_code == 201
        trip2 = r2.json()

        # Both trips armed concurrently
        active_ids = set(app1.state.manager.get_active_trip_ids())
        assert trip1["id"] in active_ids
        assert trip2["id"] in active_ids

        # Add a second passenger to Trip 1
        r_add = client.post(
            f"/api/trips/{trip1['id']}/reservations",
            json={"confirmation_number": "TRP112", "first_name": "Carol", "last_name": "Smith"},
            headers=headers,
        )
        assert r_add.status_code == 201
        res2_id = r_add.json()["id"]

        # Cancel Trip 2 and verify status & removal from active tasks
        r_cancel = client.post(f"/api/trips/{trip2['id']}/cancel", headers=headers)
        assert r_cancel.status_code == 200
        assert r_cancel.json()["status"] == "CANCELLED"
        assert trip2["id"] not in app1.state.manager.get_active_trip_ids()

        # Re-arm Trip 2
        r_arm = client.post(f"/api/trips/{trip2['id']}/arm", headers=headers)
        assert r_arm.status_code == 200
        assert trip2["id"] in app1.state.manager.get_active_trip_ids()

        # Remove second passenger from Trip 1, then cancel Trip 2 before simulated reboot
        assert (
            client.delete(
                f"/api/trips/{trip1['id']}/reservations/{res2_id}", headers=headers
            ).status_code
            == 200
        )
        assert client.post(f"/api/trips/{trip2['id']}/cancel", headers=headers).status_code == 200

    # --- SIMULATED REBOOT: Fresh app instance on the SAME data_dir ---
    settings2 = _make_settings(data_dir)
    app2 = create_app(settings2)
    with TestClient(app2) as client2:
        csrf2 = _login(client2)
        trips_after = client2.get("/api/trips").json()["trips"]
        assert len(trips_after) == 2

        by_id = {t["id"]: t for t in trips_after}
        assert by_id[trip1["id"]]["label"] == "Trip One Outbound"
        assert len(by_id[trip1["id"]]["reservations"]) == 1
        assert by_id[trip2["id"]]["status"] == "CANCELLED"

        # Active trip1 MUST be automatically restored and re-armed on startup; cancelled trip2 MUST NOT
        restored_active = set(app2.state.manager.get_active_trip_ids())
        assert trip1["id"] in restored_active
        assert trip2["id"] not in restored_active

        # Delete Trip 1 cleanly
        r_del = client2.delete(
            f"/api/trips/{trip1['id']}", headers={"X-CSRF-Token": csrf2}
        )
        assert r_del.status_code == 200
        assert len(client2.get("/api/trips").json()["trips"]) == 1


# ===========================================================================
# 2. Instant 8s Dry-Run Simulation + Zero-PII Web Push Verification
# ===========================================================================


def test_instant_dry_run_completes_and_fires_zero_pii_web_push(tmp_path: Path):
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    captured_push_payloads: list[str] = []

    def fake_webpush(subscription_info, data, **kwargs):
        captured_push_payloads.append(data)

    with patch("app.push.pywebpush.webpush", side_effect=fake_webpush):
        with TestClient(app) as client:
            csrf = _login(client)
            headers = {"X-CSRF-Token": csrf}

            # Register a browser push subscription
            r_sub = client.post(
                "/api/push/subscribe",
                json={
                    "endpoint": "https://push.example.com/sub/dryrun-test-1",
                    "keys": {
                        "p256dh": "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM",
                        "auth": "tBHItJI5svbpez7KI4CCXg",
                    },
                },
                headers=headers,
            )
            assert r_sub.status_code == 200

            # Trigger instant 8-second dry-run
            r_dry = client.post("/api/dry-run", headers=headers)
            assert r_dry.status_code == 201
            dry_trip = r_dry.json()
            dry_id = dry_trip["id"]
            assert dry_trip["is_dry_run"] is True
            assert dry_trip["engine_type"] == "mock"
            # Masked PNR only in response
            assert "DRY123" not in r_dry.text
            assert dry_trip["reservations"][0]["pnr_masked"] == "DR***3"

            # Wait up to 14s for 8s dry-run to complete
            deadline = time.time() + 14.0
            final_trip = None
            while time.time() < deadline:
                trips = client.get("/api/trips").json()["trips"]
                match = next((t for t in trips if t["id"] == dry_id), None)
                if match and match["status"] == "COMPLETED":
                    final_trip = match
                    break
                time.sleep(0.25)

            assert final_trip is not None, "8s dry-run did not complete within 14s"
            res = final_trip["reservations"][0]
            assert res["status"] == "SUCCESS"
            assert len(res["boarding_passes"]) >= 1
            pos = res["boarding_passes"][0]["position_str"]
            assert pos

            # Web Push MUST have fired with ZERO confirmation numbers or passenger names
            assert len(captured_push_payloads) == 1
            payload_str = captured_push_payloads[0]
            payload_obj = json.loads(payload_str)
            assert pos in payload_obj["body"]
            for forbidden in ("DRY123", "DR***3", "TEST", "TRAVELER"):
                assert (
                    forbidden not in payload_str.upper()
                ), f"Web Push payload leaked PII {forbidden!r}: {payload_str}"


# ===========================================================================
# 3. SSE /api/events Auth Gate & Live Streaming
# ===========================================================================


@pytest.mark.asyncio
async def test_sse_events_rejects_unauthenticated_and_streams_redacted_updates(tmp_path: Path):
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Unauthenticated SSE rejected with 401
            r_unauth = await client.get("/api/events")
            assert r_unauth.status_code == 401

            # Authenticate
            r_login = await client.post(
                "/login",
                json={"password": TEST_PASSWORD},
                headers={"Accept": "application/json"},
            )
            assert r_login.status_code == 200
            csrf = r_login.json()["csrf_token"]

            # Stream initial SSE events and a live published event with PII to verify redaction
            app.state.db.create_trip(
                label="SSE Flight",
                checkin_time_str="2026-12-30 14:00:00",
                timezone="America/Chicago",
                target_epoch=time.time() + 7200,
                engine_type="mock",
                lead_time_seconds=0.0,
                poll_interval_seconds=0.5,
                max_poll_seconds=10.0,
                reservations_input=[
                    {"confirmation_number": "SSE987", "first_name": "Nikola", "last_name": "Tesla"}
                ],
            )

            received_chunks: list[str] = []

            async def _publish_soon():
                await asyncio.sleep(0.15)
                app.state.manager.publish_event(
                    "trip_status",
                    {
                        "trip_id": "t-demo",
                        "status": "ARMED",
                        "note": "Check-in for Nikola Tesla PNR SSE987",
                    },
                )
                await asyncio.sleep(0.05)
                app.state.manager.disconnect_all_streams()

            pub_task = asyncio.create_task(_publish_soon())
            async with client.stream("GET", "/api/events") as resp:
                assert resp.status_code == 200
                assert "text/event-stream" in resp.headers.get("content-type", "")
                async for line in resp.aiter_lines():
                    received_chunks.append(line)
                    if "logout_all" in line:
                        break
            await pub_task

            stream_text = "\n".join(received_chunks)
            assert "event: connected" in stream_text
            assert "event: ntp_status" in stream_text
            assert "event: trip_status" in stream_text
            assert "SSE987" not in stream_text
            assert "Nikola" not in stream_text
            assert "Tesla" not in stream_text
            assert "SS***7" in stream_text
            assert csrf  # sanity


# ===========================================================================
# 4. Encrypted Debug Screenshots Flow (Disabled by Default, Encrypted When Enabled)
# ===========================================================================


@pytest.mark.asyncio
async def test_encrypted_debug_screenshot_disabled_by_default_and_encrypted_when_enabled(tmp_path: Path):
    fake_png = b"\x89PNG\r\n\x1a\nFAKE-PNG-PAYLOAD-FOR-ENCRYPTION-TEST"

    class FakePage:
        def is_closed(self):
            return False

        async def screenshot(self, full_page=True):
            return fake_png

    # Part A: Disabled by default -> 0 files written, callback NOT called
    callback_called = {"count": 0}

    async def cb(res_id, png_bytes, prefix):
        callback_called["count"] += 1

    client_off = PlaywrightSouthwestClient(headless=True, allow_screenshots=False, on_screenshot_callback=cb)
    client_off.pages["res-1"] = FakePage()
    await client_off._capture_debug_screenshot_async("res-1", "SEC123", "debug_test")
    assert callback_called["count"] == 0
    assert list(tmp_path.glob("*.png")) == []
    assert list(tmp_path.glob("*.enc")) == []

    # Part B: Enabled -> encrypted .enc file written with NO PNR in filename, downloadable behind auth
    settings = _make_settings(tmp_path, allow_debug_screenshots=True)
    app = create_app(settings)

    with TestClient(app) as http_client:
        csrf = _login(http_client)
        headers = {"X-CSRF-Token": csrf}

        future_dt = (datetime.now(ZoneInfo("America/Chicago")) + timedelta(days=2)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        trip = http_client.post(
            "/api/trips",
            json={
                "label": "Screenshot Trip",
                "checkin_time_str": future_dt,
                "timezone": "America/Chicago",
                "engine_type": "mock",
                "reservations": [
                    {"confirmation_number": "SCR456", "first_name": "Ada", "last_name": "Lovelace"}
                ],
            },
            headers=headers,
        ).json()
        trip_id = trip["id"]
        res_id = trip["reservations"][0]["id"]

        saved_ids: list[str] = []

        async def encrypted_cb(r_id: str, png_bytes: bytes, prefix: str):
            ss_id = app.state.db.save_encrypted_screenshot(
                trip_id, r_id, png_bytes, prefix, settings.screenshot_dir
            )
            saved_ids.append(ss_id)

        client_on = PlaywrightSouthwestClient(
            headless=True,
            allow_screenshots=True,
            on_screenshot_callback=encrypted_cb,
        )
        client_on.pages[res_id] = FakePage()
        await client_on._capture_debug_screenshot_async(res_id, "SCR456", "confirmation_SCR456")
        assert len(saved_ids) == 1
        ss_id = saved_ids[0]

        # Inspect disk: strictly .enc, chmod 0600, NO PNR in filename, NOT plaintext PNG
        enc_files = list(settings.screenshot_dir.glob("*"))
        assert len(enc_files) == 1
        enc_file = enc_files[0]
        assert enc_file.suffix == ".enc"
        assert "SCR456" not in enc_file.name
        assert stat.S_IMODE(enc_file.stat().st_mode) == 0o600
        raw_enc_bytes = enc_file.read_bytes()
        assert not raw_enc_bytes.startswith(b"\x89PNG")
        assert fake_png not in raw_enc_bytes

        # List & download behind auth
        r_list = http_client.get(f"/api/trips/{trip_id}/screenshots")
        assert r_list.status_code == 200
        shots = r_list.json()["screenshots"]
        assert len(shots) == 1
        assert shots[0]["id"] == ss_id
        assert "SCR456" not in shots[0]["label"]  # Redacted!

        r_dl = http_client.get(f"/api/screenshots/{ss_id}")
        assert r_dl.status_code == 200
        assert r_dl.headers.get("content-type") == "image/png"
        assert "no-store" in r_dl.headers.get("cache-control", "")
        assert r_dl.content == fake_png

        # Unauthenticated download rejected with 401
        with TestClient(app) as unauth_client:
            assert unauth_client.get(f"/api/screenshots/{ss_id}").status_code == 401


# ===========================================================================
# 5. Preserved Southwest Engine, Browser Stealth, NTP & Scheduler Unit Tests
# ===========================================================================


def test_models_and_schedule_parsing():
    p = Passenger(first_name="Jane", last_name="Doe")
    assert p.full_name == "JANE DOE"

    r = Reservation(confirmation_number="abc123", passenger=p)
    assert r.confirmation_number == "ABC123"

    sched = CheckInSchedule(
        checkin_time_str="2026-10-15 14:30:00",
        timezone="America/Chicago",
        lead_time_seconds=0.0,
        poll_interval_seconds=0.5,
        engine_type="browser",
        headless=True,
    )
    dt = sched.get_target_datetime()
    assert (dt.hour, dt.minute, dt.second) == (14, 30, 0)
    assert str(dt.tzinfo) == "America/Chicago"

    bp_legacy = BoardingPassInfo(passenger_name="JANE DOE", boarding_group="A", boarding_position="24")
    assert bp_legacy.position_str == "A24"

    bp_modern = BoardingPassInfo(passenger_name="JANE DOE", boarding_group="3", boarding_position="12F")
    assert bp_modern.position_str == "Group 3 (Seat 12F)"

    bp_confirmed = BoardingPassInfo(passenger_name="JANE DOE", boarding_group="Confirmed", boarding_position="")
    assert bp_confirmed.position_str == "Confirmed"


def test_ntp_sync_and_unreachable_cooldown():
    clock = NTPClockSynchronizer(servers=["127.0.0.1"])
    synced = clock.sync(timeout=0.05)
    assert synced is False
    assert isinstance(clock.get_atomic_time(), float)

    # Subsequent calls must NOT re-query NTP and block
    t0 = time.perf_counter()
    for _ in range(10):
        _ = clock.get_atomic_time()
    assert (time.perf_counter() - t0) < 0.1


def test_rotating_redacted_diagnostic_logging(tmp_path: Path):
    log_dir = tmp_path / "logs"
    lgr = setup_diagnostic_logging(log_dir=log_dir, force=True)
    lgr.info("Test log confirmationNumber=ZX12CV firstName=SecretFirst lastName=SecretLast")
    log_text = read_recent_logs(lines=20, log_dir=log_dir)
    assert "SESSION STARTED AT" in log_text
    assert "ZX12CV" not in log_text
    assert "SecretFirst" not in log_text
    assert "SecretLast" not in log_text
    assert "ZX***V" in log_text


def test_dynamic_user_agent_matches_browser_version_and_os():
    ua = build_user_agent("153.0.8010.12")
    assert "Chrome/153.0.8010.12" in ua
    assert "Chrome/124." not in ua
    assert "HeadlessChrome" not in ua
    sys_name = platform.system().lower()
    if sys_name == "linux":
        assert "X11; Linux" in ua
    elif sys_name == "darwin":
        assert "Macintosh; Intel Mac OS X" in ua


@pytest.mark.asyncio
async def test_browser_client_initialization():
    client = PlaywrightSouthwestClient(headless=True)
    await client.ensure_browser_ready()
    assert client.browser is None
    assert client.context is None
    assert client.playwright is None
    try:
        await client.start()
        assert client.browser is not None
        assert client.context is not None
    finally:
        await client.close()
        assert client.browser is None
        assert client.playwright is None


def test_parallel_multi_pnr_and_past_checkin_immediate_execution():
    now = datetime.now(ZoneInfo("America/Chicago"))
    target_str = (now + timedelta(seconds=1.1)).strftime("%Y-%m-%d %H:%M:%S")
    r1 = Reservation(confirmation_number="PARA01", passenger=Passenger(first_name="ALICE", last_name="SMITH"))
    r2 = Reservation(confirmation_number="PARA02", passenger=Passenger(first_name="BOB", last_name="SMITH"))
    r3 = Reservation(confirmation_number="PARA03", passenger=Passenger(first_name="CHARLIE", last_name="BROWN"))
    sched = CheckInSchedule(
        checkin_time_str=target_str,
        timezone="America/Chicago",
        lead_time_seconds=0.0,
        poll_interval_seconds=0.5,
        max_poll_seconds=10.0,
        engine_type="mock",
    )
    results = CheckInScheduler(reservations=[r1, r2, r3], schedule=sched, engine_type="mock").run()
    assert all(r.status == CheckInStatus.SUCCESS for r in results)
    assert all(len(r.boarding_passes) > 0 for r in (r1, r2, r3))

    # Past check-in executes immediately
    past_str = (now - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    p1 = Reservation(confirmation_number="PAST01", passenger=Passenger(first_name="CARSON", last_name="MCDONALD"))
    p2 = Reservation(confirmation_number="PAST02", passenger=Passenger(first_name="CORBIN", last_name="MCDONALD"))
    past_sched = CheckInSchedule(
        checkin_time_str=past_str,
        timezone="America/Chicago",
        lead_time_seconds=0.0,
        poll_interval_seconds=0.5,
        max_poll_seconds=5.0,
        engine_type="mock",
    )
    t0 = time.time()
    past_results = CheckInScheduler(reservations=[p1, p2], schedule=past_sched, engine_type="mock").run()
    assert all(r.status == CheckInStatus.SUCCESS for r in past_results)
    assert (time.time() - t0) < 3.0


@pytest.mark.asyncio
async def test_dom_boarding_pass_and_multi_passenger_shared_pnr_extraction():
    class MockPage:
        def __init__(self, text):
            self._text = text

        async def inner_text(self, selector):
            return self._text

    client = PlaywrightSouthwestClient(headless=True)
    res = Reservation(
        confirmation_number="BLC5LE",
        passenger=Passenger(first_name="CORBIN", last_name="MC DONALD"),
    )
    modern_text = "Boarding group 3\nSeat 12F Window\nFLIGHT # WN991"
    passes = await client._extract_boarding_passes_from_dom_async(MockPage(modern_text), res)
    assert len(passes) == 1
    assert passes[0].position_str == "Group 3 (Seat 12F)"

    legacy_text = "BOARDING PASS\nBoarding Group: A\nPosition: 24\nFlight: WN 452"
    passes_legacy = await client._extract_boarding_passes_from_dom_async(MockPage(legacy_text), res)
    assert len(passes_legacy) == 1
    assert passes_legacy[0].position_str == "A24"

    shared_text = """
    You're checked in!
    Confirmation # AQ7WLD
    Crystal Lee Mc Donald
    RR# 20432146114
    8
    26A
    Window
    Jacob M Mc Donald
    RR# 142188476
    8
    26B
    Middle
    """
    res_c = Reservation(confirmation_number="AQ7WLD", passenger=Passenger(first_name="CRYSTAL", last_name="MC DONALD"))
    res_j = Reservation(confirmation_number="AQ7WLD", passenger=Passenger(first_name="JACOB", last_name="MC DONALD"))
    c_passes = await client._extract_boarding_passes_from_dom_async(MockPage(shared_text), res_c)
    j_passes = await client._extract_boarding_passes_from_dom_async(MockPage(shared_text), res_j)
    assert c_passes[0].boarding_position == "26A"
    assert j_passes[0].boarding_position == "26B"


@pytest.mark.asyncio
async def test_review_page_detection_and_bot_block_and_self_heal_and_dedup():
    class FakePage:
        def __init__(self, url, present_selectors):
            self.url = url
            self._present = set(present_selectors)

        async def query_selector(self, selector):
            for part in (s.strip() for s in selector.split(",")):
                if part in self._present:
                    return object()
            return None

    client = PlaywrightSouthwestClient(headless=True)
    step1 = FakePage(
        "https://www.southwest.com/air/check-in/",
        {"#confirmationNumber", "#form-mixin--submit-button", "button.submit-button"},
    )
    assert await client._is_on_review_page(step1, step1.url) is False
    step2 = FakePage("https://www.southwest.com/air/check-in/review.html?searchToken=abc", {"button.submit-button"})
    assert await client._is_on_review_page(step2, step2.url) is True
    confirm = FakePage("https://www.southwest.com/air/check-in/confirmation.html", {"button:has-text('Check in')"})
    assert await client._is_on_review_page(confirm, confirm.url) is False

    # Bot block 403050700 triggers context rotation
    class FakeElem:
        def __init__(self, text=""):
            self._text = text

        async def inner_text(self):
            return self._text

        async def click(self, timeout=None):
            return None

    class FakeBlockedPage:
        url = "https://www.southwest.com/air/check-in/index.html"

        def is_closed(self):
            return False

        async def query_selector(self, selector):
            if "#confirmationNumber" in selector or "#form-mixin--submit-button" in selector:
                return FakeElem()
            return None

        async def query_selector_all(self, selector):
            return [FakeElem("We are unable to process your request.")]

        async def input_value(self, selector):
            return "AFYBEU"

        async def fill(self, selector, val, timeout=None):
            return None

        async def wait_for_url(self, *args, **kwargs):
            raise TimeoutError("stayed")

        async def wait_for_timeout(self, ms):
            return None

        async def inner_text(self, selector):
            return "We are unable to process your request."

        async def screenshot(self, full_page=True):
            return b""

    res = Reservation(id="res001", confirmation_number="AFYBEU", passenger=Passenger(first_name="JACOB", last_name="MC DONALD"))
    page = FakeBlockedPage()
    orig_qs = page.query_selector

    async def qs_bot(sel):
        if "#form-mixin--submit-button" in sel:
            client._last_api_responses[res.id] = {
                "status": 403,
                "url": "https://www.southwest.com/api/air-checkin/v1/air-checkin/page/air/check-in/review",
                "code": 403050700,
                "form_error_codes": [],
                "body": '{"code": 403050700}',
            }
        return await orig_qs(sel)

    page.query_selector = qs_bot
    client.pages[res.id] = page
    rotated = {"called": False}

    async def fake_rotate():
        rotated["called"] = True
        client.pages.clear()
        return True

    client._rotate_context = fake_rotate
    now = time.time()
    result = await client.attempt_checkin_single(res, 1, now, now)
    assert result.status == CheckInStatus.BLOCKED
    assert rotated["called"] is True

    # Missing tab self-heals
    client2 = PlaywrightSouthwestClient(headless=True)
    res_heal = Reservation(id="heal01", confirmation_number="HEAL01", passenger=Passenger(first_name="JANE", last_name="DOE"))

    class FakeConfirmedPage:
        url = "https://www.southwest.com/air/check-in/confirmation.html"

        def is_closed(self):
            return False

        async def inner_text(self, selector):
            return "You're checked in! Boarding group 2 Seat 10A"

        async def screenshot(self, full_page=True):
            return b""

    reprepared = {"count": 0}

    async def fake_prep(r, max_attempts=3):
        reprepared["count"] += 1
        client2.pages[r.id] = FakeConfirmedPage()
        return True

    client2._prepare_single_reservation = fake_prep
    r_heal = await client2.attempt_checkin_single(res_heal, 1, now, now)
    assert reprepared["count"] == 1
    assert r_heal.status == CheckInStatus.SUCCESS

    # Shared PNR deduplication propagates seats to both passengers
    client3 = PlaywrightSouthwestClient(headless=True)
    p1 = Reservation(id="p1", confirmation_number="AFYBEU", passenger=Passenger(first_name="JACOB", last_name="MC DONALD"))
    p2 = Reservation(id="p2", confirmation_number="AFYBEU", passenger=Passenger(first_name="CRYSTAL", last_name="MC DONALD"))

    class SharedConfirmedPage(FakeConfirmedPage):
        async def inner_text(self, selector):
            return (
                "You're checked in!\nConfirmation # AFYBEU\n"
                "Crystal Lee Mc Donald\nRR# 20432146114\n8\n26A\nWindow\n"
                "Jacob M Mc Donald\nRR# 142188476\n8\n26B\nMiddle\n"
            )

    client3.pages[p1.id] = SharedConfirmedPage()
    submits: list[str] = []
    orig_single = client3.attempt_checkin_single

    async def spy_single(r, attempt_num, target_epoch, current_epoch):
        submits.append(r.id)
        return await orig_single(r, attempt_num, target_epoch, current_epoch)

    client3.attempt_checkin_single = spy_single
    dedup_results = await client3.attempt_checkin_all([p1, p2], 1, now, now)
    assert submits == ["p1"]
    res_map = {r.reservation_id: r for r in dedup_results}
    assert res_map["p1"].boarding_passes[0].boarding_position == "26B"
    assert res_map["p2"].boarding_passes[0].boarding_position == "26A"


def test_scheduler_slow_prepare_and_warm_preflight():
    class SlowPrepareClient:
        def __init__(self):
            self.attempts = 0

        async def prepare_reservations(self, reservations):
            await asyncio.sleep(1.2)
            return True

        async def attempt_checkin_all(self, reservations, attempt_num, target_epoch, current_epoch):
            self.attempts += 1
            return [
                CheckInAttemptResult(
                    timestamp=current_epoch,
                    attempt_number=attempt_num,
                    reservation_id=r.id,
                    status=CheckInStatus.SUCCESS,
                    message="Recovered",
                    boarding_passes=[
                        BoardingPassInfo(
                            passenger_name=r.passenger.full_name,
                            boarding_group="A",
                            boarding_position="20",
                        )
                    ],
                    raw_response_code=200,
                )
                for r in reservations
            ]

    now = datetime.now(ZoneInfo("America/Chicago"))
    sched = CheckInSchedule(
        checkin_time_str=(now + timedelta(seconds=0.1)).strftime("%Y-%m-%d %H:%M:%S"),
        timezone="America/Chicago",
        lead_time_seconds=0.0,
        poll_interval_seconds=0.1,
        max_poll_seconds=1.0,
        engine_type="mock",
    )
    res = Reservation(confirmation_number="SLOW01", passenger=Passenger(first_name="JANE", last_name="DOE"))
    scheduler = CheckInScheduler(reservations=[res], schedule=sched, engine_type="mock")
    slow = SlowPrepareClient()
    scheduler.client = slow
    results = scheduler.run()
    assert slow.attempts >= 1
    assert results[0].status == CheckInStatus.SUCCESS

    # Warm preflight when target imminent
    class WarmCheckClient(SlowPrepareClient):
        def __init__(self):
            super().__init__()
            self.preflight_keep_open = None

        async def ensure_browser_ready(self, auto_install=True, keep_open=False):
            self.preflight_keep_open = keep_open

        async def prepare_reservations(self, reservations):
            return True

    now2 = datetime.now(ZoneInfo("America/Chicago"))
    sched2 = CheckInSchedule(
        checkin_time_str=(now2 + timedelta(seconds=2.0)).strftime("%Y-%m-%d %H:%M:%S"),
        timezone="America/Chicago",
        lead_time_seconds=0.0,
        poll_interval_seconds=0.1,
        max_poll_seconds=5.0,
        engine_type="mock",
    )
    res2 = Reservation(confirmation_number="WARM01", passenger=Passenger(first_name="JANE", last_name="DOE"))
    scheduler2 = CheckInScheduler(reservations=[res2], schedule=sched2, engine_type="mock")
    warm = WarmCheckClient()
    scheduler2.client = warm
    scheduler2.run()
    assert PREPARE_LEAD_SECONDS >= 45.0
    assert warm.preflight_keep_open is True


@pytest.mark.asyncio
async def test_reservation_not_found_classified_as_failed_not_too_early():
    class FakeElem:
        def __init__(self, text=""):
            self._text = text

        async def inner_text(self):
            return self._text

        async def click(self, timeout=None):
            return None

    class FakeNotFoundPage:
        url = "https://www.southwest.com/air/check-in/index.html"

        def is_closed(self):
            return False

        async def query_selector(self, selector):
            if "#confirmationNumber" in selector or "#form-mixin--submit-button" in selector:
                return FakeElem()
            return None

        async def query_selector_all(self, selector):
            return [
                FakeElem(
                    "We are unable to retrieve your reservation.\n"
                    "Check in is only allowed within 24 hours of your flight."
                )
            ]

        async def input_value(self, selector):
            return "ZZZZZZ"

        async def fill(self, selector, val, timeout=None):
            return None

        async def wait_for_url(self, *args, **kwargs):
            raise TimeoutError("stayed")

        async def wait_for_timeout(self, ms):
            return None

        async def inner_text(self, selector):
            return "We are unable to retrieve your reservation."

        async def screenshot(self, full_page=True):
            return b""

    client = PlaywrightSouthwestClient(headless=True)
    res = Reservation(id="nf01", confirmation_number="ZZZZZZ", passenger=Passenger(first_name="JOHN", last_name="DOE"))
    page = FakeNotFoundPage()
    orig_qs = page.query_selector

    async def qs_with_api(sel):
        if "#form-mixin--submit-button" in sel:
            client._last_api_responses[res.id] = {
                "status": 404,
                "url": "https://www.southwest.com/api/air-checkin/v1/air-checkin/page/air/check-in/review",
                "code": None,
                "form_error_codes": ["ERROR__RESERVATION_NOT_FOUND", "404611301"],
                "body": "{}",
            }
        return await orig_qs(sel)

    page.query_selector = qs_with_api
    client.pages[res.id] = page
    now = time.time()
    result = await client.attempt_checkin_single(res, 1, now, now)
    assert result.status == CheckInStatus.FAILED
