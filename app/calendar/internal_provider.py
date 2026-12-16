"""Internal database-backed calendar provider (production fallback and isolated simulator test calendar)."""

import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from app.calendar.base import BusyInterval, CalendarEvent, CalendarProvider
from app.db.models import ensure_utc
from app.db.repository import ChatbotRepository


class InternalCalendarProvider(CalendarProvider):
    """Stores and queries busy slots inside the appointments table (isolated by is_sandbox flag)."""

    def __init__(
        self,
        db: Session,
        *,
        clinic_id: int | None,
        clinic_name: str,
        is_sandbox: bool = False,
    ):
        self.db = db
        self.clinic_id = clinic_id
        self.clinic_name = clinic_name
        self.is_sandbox = bool(is_sandbox)
        self.provider_name = "test_calendar" if self.is_sandbox else "internal"

    def list_busy_intervals(
        self,
        start_utc: datetime,
        end_utc: datetime,
        *,
        exclude_appointment_id: int | None = None,
    ) -> list[BusyInterval]:
        repo = ChatbotRepository(self.db)
        rows = repo.list_internal_busy_intervals(
            clinic_id=self.clinic_id,
            clinic_name=self.clinic_name,
            start_utc=start_utc,
            end_utc=end_utc,
            is_sandbox=self.is_sandbox,
            exclude_appointment_id=exclude_appointment_id,
        )
        intervals: list[BusyInterval] = []
        for row in rows:
            s_utc = ensure_utc(row.starts_at)
            e_utc = ensure_utc(row.ends_at)
            if s_utc and e_utc:
                intervals.append(BusyInterval(start=s_utc, end=e_utc, summary=row.service_name))
        return intervals

    def list_upcoming_events(
        self,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[CalendarEvent]:
        repo = ChatbotRepository(self.db)
        rows = repo.list_internal_busy_intervals(
            clinic_id=self.clinic_id,
            clinic_name=self.clinic_name,
            start_utc=start_utc,
            end_utc=end_utc,
            is_sandbox=self.is_sandbox,
        )
        events: list[CalendarEvent] = []
        for row in rows:
            s_utc = ensure_utc(row.starts_at)
            e_utc = ensure_utc(row.ends_at)
            if not s_utc or not e_utc:
                continue
            events.append(
                CalendarEvent(
                    event_id=row.external_event_id or f"local:{row.id}",
                    calendar_id=self.provider_name,
                    summary=f"{row.service_name} - {row.patient_name or row.patient_phone}",
                    starts_at=s_utc,
                    ends_at=e_utc,
                    description=row.notes or "",
                    status=row.status,
                )
            )
        return events

    def create_event(
        self,
        *,
        summary: str,
        description: str,
        starts_at: datetime,
        ends_at: datetime,
        timezone_name: str,
    ) -> CalendarEvent:
        prefix = "test" if self.is_sandbox else "local"
        event_id = f"{prefix}:{uuid.uuid4().hex[:12]}"
        return CalendarEvent(
            event_id=event_id,
            calendar_id=self.provider_name,
            summary=summary,
            starts_at=ensure_utc(starts_at) or starts_at,
            ends_at=ensure_utc(ends_at) or ends_at,
            description=description,
            status="confirmed",
        )

    def update_event_status_marker(self, event_id: str, marker: str) -> bool:
        return True

    def cancel_event(self, event_id: str) -> bool:
        return True

    def event_exists(self, event_id: str) -> bool:
        return True
