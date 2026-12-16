"""Factory resolving the active CalendarProvider per clinic and sandbox isolation."""

import logging

import httpx
from sqlalchemy.orm import Session

from app.bot.clinic_config import ClinicConfig
from app.calendar.base import CalendarProvider, CalendarProviderError
from app.calendar.google_provider import GoogleCalendarProvider, load_service_account_info
from app.calendar.internal_provider import InternalCalendarProvider

logger = logging.getLogger(__name__)


def get_service_account_email() -> str | None:
    """Return the public Service Account email so clinics know which address to share their calendar with."""
    info = load_service_account_info()
    if not info:
        return None
    email = (info.get("client_email") or "").strip()
    return email or None


def is_google_calendar_ready(clinic_config: ClinicConfig) -> bool:
    """Return True when clinic uses google_calendar, has calendar ID, and agency Service Account is loaded."""
    return (
        clinic_config.clinic.calendar_provider == "google_calendar"
        and bool((clinic_config.clinic.google_calendar_id or "").strip())
        and load_service_account_info() is not None
    )


def get_calendar_provider(
    clinic_config: ClinicConfig,
    *,
    db: Session,
    clinic_id: int | None,
    clinic_name: str | None = None,
    is_sandbox: bool = False,
    google_transport: httpx.BaseTransport | None = None,
    strict_google: bool = False,
) -> CalendarProvider:
    """Resolve CalendarProvider for a clinic, isolating /chat simulator sessions into the test calendar."""
    resolved_name = clinic_name or clinic_config.clinic.name
    if is_sandbox:
        return InternalCalendarProvider(
            db,
            clinic_id=clinic_id,
            clinic_name=resolved_name,
            is_sandbox=True,
        )

    if clinic_config.clinic.calendar_provider == "google_calendar":
        cal_id = (clinic_config.clinic.google_calendar_id or "").strip()
        if cal_id:
            try:
                return GoogleCalendarProvider(
                    calendar_id=cal_id,
                    transport=google_transport,
                )
            except CalendarProviderError as err:
                if strict_google:
                    raise
                logger.warning(
                    "Google Calendar indisponível para '%s' (%s); usando agenda interna como fallback.",
                    resolved_name,
                    err,
                )
        elif strict_google:
            raise CalendarProviderError("Google Calendar selecionado, mas nenhum Calendar ID foi informado.")

    return InternalCalendarProvider(
        db,
        clinic_id=clinic_id,
        clinic_name=resolved_name,
        is_sandbox=False,
    )
