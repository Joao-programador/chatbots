"""Pluggable calendar providers and real-time slot availability engine."""

from app.calendar.base import BusyInterval, CalendarEvent, CalendarProvider, CalendarProviderError, SlotOption
from app.calendar.factory import get_calendar_provider, get_service_account_email, is_google_calendar_ready
from app.calendar.google_provider import GoogleCalendarProvider
from app.calendar.internal_provider import InternalCalendarProvider
from app.calendar.slot_engine import (
    compute_available_slots,
    extract_patient_name_from_calendar_event,
    extract_phone_from_calendar_event,
    format_slot_label_pt,
    is_slot_still_free,
    resolve_service_duration,
)

__all__ = [
    "BusyInterval",
    "CalendarEvent",
    "CalendarProvider",
    "CalendarProviderError",
    "GoogleCalendarProvider",
    "InternalCalendarProvider",
    "SlotOption",
    "compute_available_slots",
    "extract_patient_name_from_calendar_event",
    "extract_phone_from_calendar_event",
    "format_slot_label_pt",
    "get_calendar_provider",
    "get_service_account_email",
    "is_google_calendar_ready",
    "is_slot_still_free",
    "resolve_service_duration",
]
