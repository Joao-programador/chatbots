"""Abstract calendar provider interfaces and shared scheduling data contracts."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime


class CalendarProviderError(Exception):
    """Raised when an external or internal calendar operation fails."""


@dataclass(frozen=True)
class BusyInterval:
    """Represents a busy UTC interval blocking new bookings."""

    start: datetime
    end: datetime
    summary: str = ""


@dataclass(frozen=True)
class CalendarEvent:
    """Represents a concrete event stored in an internal or external calendar."""

    event_id: str
    calendar_id: str
    summary: str
    starts_at: datetime
    ends_at: datetime
    description: str = ""
    status: str = "confirmed"


@dataclass(frozen=True)
class SlotOption:
    """Represents a verified available appointment slot presented to a patient."""

    starts_at: datetime
    ends_at: datetime
    label: str
    iso_key: str
    duration_minutes: int


class CalendarProvider(ABC):
    """Abstract calendar provider supporting internal DB calendars, test calendars, and Google Calendar."""

    provider_name: str = "internal"

    @abstractmethod
    def list_busy_intervals(
        self,
        start_utc: datetime,
        end_utc: datetime,
        *,
        exclude_appointment_id: int | None = None,
    ) -> list[BusyInterval]:
        """Return busy UTC intervals within [start_utc, end_utc)."""

    @abstractmethod
    def list_upcoming_events(
        self,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[CalendarEvent]:
        """Return concrete upcoming events within [start_utc, end_utc) for reminder sync."""

    @abstractmethod
    def create_event(
        self,
        *,
        summary: str,
        description: str,
        starts_at: datetime,
        ends_at: datetime,
        timezone_name: str,
    ) -> CalendarEvent:
        """Create a confirmed event in the underlying calendar."""

    @abstractmethod
    def update_event_status_marker(self, event_id: str, marker: str) -> bool:
        """Update an event title/status marker (e.g. '[Confirmado]') when present."""

    @abstractmethod
    def cancel_event(self, event_id: str) -> bool:
        """Cancel or delete an event from the underlying calendar."""

    @abstractmethod
    def event_exists(self, event_id: str) -> bool:
        """Return True if the event still exists and is not cancelled in the calendar."""
