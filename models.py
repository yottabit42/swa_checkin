"""Data models and API schemas for Southwest Airlines Automated Check-in Application."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
import re
from typing import List, Optional
import uuid
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator


VALID_ENGINE_TYPES = {"browser", "api", "mock"}


class CheckInStatus(str, Enum):
    IDLE = "IDLE"
    WAITING = "WAITING"
    POLLING = "POLLING"
    TOO_EARLY = "TOO_EARLY"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    ERROR = "ERROR"
    BLOCKED = "BLOCKED"


class TripStatus(str, Enum):
    SCHEDULED = "SCHEDULED"
    PREFLIGHT = "PREFLIGHT"
    COUNTDOWN = "COUNTDOWN"
    PREPARING = "PREPARING"
    ARMED = "ARMED"
    POLLING = "POLLING"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


ACTIVE_TRIP_STATUSES = {
    TripStatus.SCHEDULED.value,
    TripStatus.PREFLIGHT.value,
    TripStatus.COUNTDOWN.value,
    TripStatus.PREPARING.value,
    TripStatus.ARMED.value,
    TripStatus.POLLING.value,
}


def _validate_name_value(v: str) -> str:
    clean = v.strip().upper()
    if not clean:
        raise ValueError("Name cannot be empty.")
    if len(clean) > 64:
        raise ValueError("Name must be 64 characters or fewer.")
    if not re.match(r"^[A-Z\s'\-]+$", clean):
        raise ValueError("Name can only contain alphabetic characters, hyphens, and apostrophes.")
    return clean


def _validate_pnr_value(v: str) -> str:
    clean = v.strip().upper()
    if not re.match(r"^[A-Z0-9]{6}$", clean):
        raise ValueError("Confirmation number must be exactly 6 alphanumeric characters.")
    return clean


def _validate_timezone_value(v: str) -> str:
    clean = v.strip()
    try:
        ZoneInfo(clean)
        return clean
    except Exception:
        raise ValueError(f"Unknown timezone '{v}'. Must be a valid IANA timezone like 'America/Chicago'.")


def _validate_engine_value(v: str) -> str:
    clean = v.strip().lower()
    if clean not in VALID_ENGINE_TYPES:
        raise ValueError(f"Invalid engine_type '{v}'. Must be one of: browser, api, mock.")
    return clean


def parse_checkin_datetime(time_str: str, timezone_str: str) -> datetime:
    """Parses a 24-hour date/time string into a timezone-aware datetime."""
    cleaned = time_str.strip()
    tz = ZoneInfo(timezone_str.strip())

    formats = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
    ]
    dt = None
    for fmt in formats:
        try:
            dt = datetime.strptime(cleaned, fmt)
            break
        except ValueError:
            continue

    if dt is None:
        raise ValueError(
            "Invalid date/time format. Expected 24-hour format: 'YYYY-MM-DD HH:MM:SS' or 'YYYY-MM-DD HH:MM'."
        )

    return dt.replace(tzinfo=tz)


class Passenger(BaseModel):
    first_name: str = Field(..., description="Passenger first name")
    last_name: str = Field(..., description="Passenger surname / last name")

    @field_validator("first_name", "last_name")
    @classmethod
    def clean_name(cls, v: str) -> str:
        return _validate_name_value(v)

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}"


class BoardingPassInfo(BaseModel):
    passenger_name: str
    flight_number: Optional[str] = None
    departure_airport: Optional[str] = None
    arrival_airport: Optional[str] = None
    boarding_group: Optional[str] = None  # e.g., 'A' or '3'
    boarding_position: Optional[str] = None  # e.g., '24' or '12F'

    @property
    def position_str(self) -> str:
        if self.boarding_group and self.boarding_position:
            if self.boarding_group.isdigit() or len(self.boarding_group) > 1:
                return f"Group {self.boarding_group} (Seat {self.boarding_position})"
            return f"{self.boarding_group}{self.boarding_position}"
        elif self.boarding_group:
            if self.boarding_group.isdigit():
                return f"Group {self.boarding_group}"
            return self.boarding_group
        elif self.boarding_position:
            return f"Seat {self.boarding_position}"
        return "Confirmed"


class Reservation(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    confirmation_number: str = Field(..., description="6-character alphanumeric confirmation number")
    passenger: Passenger
    status: CheckInStatus = CheckInStatus.IDLE
    boarding_passes: List[BoardingPassInfo] = Field(default_factory=list)
    last_message: Optional[str] = None
    checked_in_at: Optional[datetime] = None

    @field_validator("confirmation_number")
    @classmethod
    def validate_pnr(cls, v: str) -> str:
        return _validate_pnr_value(v)


class CheckInSchedule(BaseModel):
    checkin_time_str: str = Field(
        ...,
        description="Check-in time in 24-hour format: YYYY-MM-DD HH:MM:SS or YYYY-MM-DD HH:MM",
    )
    timezone: str = Field(
        default="America/Chicago",
        description="IANA timezone (e.g., America/Chicago, America/New_York, America/Los_Angeles)",
    )
    lead_time_seconds: float = Field(
        default=0.0,
        ge=0.0,
        le=10.0,
        description="Number of seconds before check-in time to start polling (default 0.0: exact check-in time)",
    )
    poll_interval_seconds: float = Field(
        default=0.5,
        ge=0.1,
        le=10.0,
        description="Polling frequency in seconds (default 0.5s or immediately after attempt finishes)",
    )
    max_poll_seconds: float = Field(
        default=30.0,
        ge=1.0,
        le=300.0,
        description="Maximum seconds to keep retrying after check-in time (default 30.0)",
    )
    engine_type: str = Field(
        default="browser",
        description="Check-in engine: 'browser' (stealth headless browser), 'api' (direct HTTP), or 'mock'",
    )
    headless: bool = Field(
        default=True,
        description="Whether to run browser in headless mode (True) or visible mode (False)",
    )

    @field_validator("timezone")
    @classmethod
    def validate_tz(cls, v: str) -> str:
        return _validate_timezone_value(v)

    @field_validator("engine_type")
    @classmethod
    def validate_engine(cls, v: str) -> str:
        return _validate_engine_value(v)

    def get_target_datetime(self) -> datetime:
        """Parses the 24-hour format string into a timezone-aware datetime."""
        return parse_checkin_datetime(self.checkin_time_str, self.timezone)

    def get_target_epoch(self) -> float:
        """Returns the target epoch timestamp in UTC."""
        return self.get_target_datetime().timestamp()


class CheckInAttemptResult(BaseModel):
    timestamp: float
    attempt_number: int
    reservation_id: str
    status: CheckInStatus
    message: str
    boarding_passes: List[BoardingPassInfo] = Field(default_factory=list)
    raw_response_code: Optional[int] = None


# ---------------------------------------------------------------------------
# Web API Request / Response Schemas
# ---------------------------------------------------------------------------


class ReservationCreateRequest(BaseModel):
    confirmation_number: str
    first_name: str
    last_name: str

    @field_validator("confirmation_number")
    @classmethod
    def validate_pnr(cls, v: str) -> str:
        return _validate_pnr_value(v)

    @field_validator("first_name", "last_name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        return _validate_name_value(v)


class TripCreateRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=120)
    checkin_time_str: str
    timezone: str = "America/Chicago"
    engine_type: str = "browser"
    lead_time_seconds: float = Field(default=0.0, ge=0.0, le=10.0)
    poll_interval_seconds: float = Field(default=0.5, ge=0.1, le=10.0)
    max_poll_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    reservations: List[ReservationCreateRequest] = Field(..., min_length=1, max_length=20)

    @field_validator("label")
    @classmethod
    def clean_label(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Trip label cannot be empty.")
        return cleaned

    @field_validator("timezone")
    @classmethod
    def validate_tz(cls, v: str) -> str:
        return _validate_timezone_value(v)

    @field_validator("engine_type")
    @classmethod
    def validate_engine(cls, v: str) -> str:
        return _validate_engine_value(v)

    def get_target_epoch(self) -> float:
        return parse_checkin_datetime(self.checkin_time_str, self.timezone).timestamp()


class TripUpdateRequest(BaseModel):
    label: Optional[str] = Field(default=None, min_length=1, max_length=120)
    checkin_time_str: Optional[str] = None
    timezone: Optional[str] = None
    engine_type: Optional[str] = None
    lead_time_seconds: Optional[float] = Field(default=None, ge=0.0, le=10.0)
    poll_interval_seconds: Optional[float] = Field(default=None, ge=0.1, le=10.0)
    max_poll_seconds: Optional[float] = Field(default=None, ge=1.0, le=300.0)

    @field_validator("label")
    @classmethod
    def clean_label(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Trip label cannot be empty.")
        return cleaned

    @field_validator("timezone")
    @classmethod
    def validate_tz(cls, v: Optional[str]) -> Optional[str]:
        return _validate_timezone_value(v) if v is not None else None

    @field_validator("engine_type")
    @classmethod
    def validate_engine(cls, v: Optional[str]) -> Optional[str]:
        return _validate_engine_value(v) if v is not None else None


class SettingsUpdateRequest(BaseModel):
    default_timezone: Optional[str] = None
    default_engine: Optional[str] = None
    default_poll_interval_seconds: Optional[float] = Field(default=None, ge=0.1, le=10.0)
    default_max_poll_seconds: Optional[float] = Field(default=None, ge=1.0, le=300.0)
    allow_debug_screenshots: Optional[bool] = None

    @field_validator("default_timezone")
    @classmethod
    def validate_tz(cls, v: Optional[str]) -> Optional[str]:
        return _validate_timezone_value(v) if v is not None else None

    @field_validator("default_engine")
    @classmethod
    def validate_engine(cls, v: Optional[str]) -> Optional[str]:
        return _validate_engine_value(v) if v is not None else None


class PushSubscriptionKeys(BaseModel):
    p256dh: str = Field(..., min_length=16, max_length=512)
    auth: str = Field(..., min_length=8, max_length=256)


class PushSubscribeRequest(BaseModel):
    endpoint: str = Field(..., min_length=10, max_length=2048)
    keys: PushSubscriptionKeys
