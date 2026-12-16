"""Google Calendar REST v3 provider authenticated via agency Service Account (lightweight httpx + google-auth)."""

import json
import logging
import re
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import httpx
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account

from app.calendar.base import BusyInterval, CalendarEvent, CalendarProvider, CalendarProviderError
from app.config import settings
from app.db.models import ensure_utc

logger = logging.getLogger(__name__)

GOOGLE_CALENDAR_SCOPES = ["https://www.googleapis.com/auth/calendar"]
GOOGLE_CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"
_MARKER_PREFIX_RE = re.compile(r"^(?:\[[^\]]+\]\s*)+")


def load_service_account_info() -> dict | None:
    """Load agency Google Service Account JSON dict from settings without exposing secrets."""
    raw_json = (settings.google_service_account_json or "").strip()
    if raw_json:
        try:
            data = json.loads(raw_json)
            if isinstance(data, dict) and data.get("client_email") and data.get("private_key"):
                return data
        except Exception as err:
            logger.warning("GOOGLE_SERVICE_ACCOUNT_JSON inválido: %s", err)
            return None

    file_path = (settings.google_service_account_file or "").strip()
    if file_path:
        path = Path(file_path)
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("client_email") and data.get("private_key"):
                    return data
            except Exception as err:
                logger.warning("Falha ao ler GOOGLE_SERVICE_ACCOUNT_FILE: %s", err)
                return None
    return None


def _parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse RFC3339 / ISO-8601 Google Calendar timestamp into UTC datetime."""
    cleaned = (value or "").strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    return ensure_utc(dt)


def _format_rfc3339_utc(dt: datetime) -> str:
    """Format a datetime as UTC RFC3339 string with Z suffix."""
    utc_dt = ensure_utc(dt) or dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class GoogleCalendarProvider(CalendarProvider):
    """Google Calendar API v3 integration via Service Account credentials."""

    provider_name = "google_calendar"

    def __init__(
        self,
        *,
        calendar_id: str,
        service_account_info: dict | None = None,
        token_provider: Callable[[], str] | None = None,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ):
        cleaned_id = (calendar_id or "").strip()
        if not cleaned_id:
            raise CalendarProviderError("Google Calendar ID não informado para a clínica.")
        self.calendar_id = cleaned_id
        self.timeout = timeout
        self.transport = transport
        self._token_provider = token_provider
        self._credentials = None
        self._cred_lock = threading.Lock()

        if self._token_provider is None:
            info = service_account_info or load_service_account_info()
            if not info:
                raise CalendarProviderError(
                    "Credenciais Google Service Account não configuradas (GOOGLE_SERVICE_ACCOUNT_JSON/FILE)."
                )
            self._credentials = service_account.Credentials.from_service_account_info(
                info,
                scopes=GOOGLE_CALENDAR_SCOPES,
            )

    def _get_bearer_token(self) -> str:
        if self._token_provider is not None:
            return self._token_provider()
        with self._cred_lock:
            if not self._credentials.valid:
                self._credentials.refresh(GoogleAuthRequest())
            if not self._credentials.token:
                raise CalendarProviderError("Falha ao obter token OAuth da Service Account do Google.")
            return self._credentials.token

    def _request(self, method: str, path: str, *, json_body: dict | None = None, params: dict | None = None) -> httpx.Response:
        token = self._get_bearer_token()
        url = f"{GOOGLE_CALENDAR_API_BASE}{path}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            with httpx.Client(timeout=self.timeout, follow_redirects=False, transport=self.transport) as client:
                return client.request(method, url, headers=headers, json=json_body, params=params)
        except Exception as err:
            raise CalendarProviderError(f"Erro de comunicação com Google Calendar: {err}") from err

    def list_busy_intervals(
        self,
        start_utc: datetime,
        end_utc: datetime,
        *,
        exclude_appointment_id: int | None = None,
    ) -> list[BusyInterval]:
        payload = {
            "timeMin": _format_rfc3339_utc(start_utc),
            "timeMax": _format_rfc3339_utc(end_utc),
            "items": [{"id": self.calendar_id}],
        }
        response = self._request("POST", "/freeBusy", json_body=payload)
        if not response.is_success:
            raise CalendarProviderError(
                f"Google Calendar FreeBusy falhou (HTTP {response.status_code}): {response.text[:300]}"
            )
        data = response.json()
        cal_block = data.get("calendars", {}).get(self.calendar_id, {})
        errors = cal_block.get("errors") or []
        if errors:
            raise CalendarProviderError(f"Google Calendar retornou erro para agenda: {errors}")

        intervals: list[BusyInterval] = []
        for item in cal_block.get("busy", []):
            s_dt = _parse_iso_datetime(item.get("start"))
            e_dt = _parse_iso_datetime(item.get("end"))
            if s_dt and e_dt and e_dt > s_dt:
                intervals.append(BusyInterval(start=s_dt, end=e_dt))
        return intervals

    def list_upcoming_events(
        self,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[CalendarEvent]:
        encoded_cal = quote(self.calendar_id, safe="")
        params = {
            "timeMin": _format_rfc3339_utc(start_utc),
            "timeMax": _format_rfc3339_utc(end_utc),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": "250",
        }
        response = self._request("GET", f"/calendars/{encoded_cal}/events", params=params)
        if not response.is_success:
            raise CalendarProviderError(
                f"Google Calendar list events falhou (HTTP {response.status_code}): {response.text[:300]}"
            )
        data = response.json()
        events: list[CalendarEvent] = []
        for item in data.get("items", []):
            if (item.get("status") or "").lower() == "cancelled":
                continue
            start_obj = item.get("start") or {}
            end_obj = item.get("end") or {}
            # Skip all-day events without exact dateTime to avoid spamming midnight reminders
            s_dt = _parse_iso_datetime(start_obj.get("dateTime"))
            e_dt = _parse_iso_datetime(end_obj.get("dateTime"))
            event_id = (item.get("id") or "").strip()
            if not s_dt or not e_dt or not event_id:
                continue
            events.append(
                CalendarEvent(
                    event_id=event_id,
                    calendar_id=self.calendar_id,
                    summary=(item.get("summary") or "Consulta").strip(),
                    starts_at=s_dt,
                    ends_at=e_dt,
                    description=(item.get("description") or "").strip(),
                    status=(item.get("status") or "confirmed").lower(),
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
        encoded_cal = quote(self.calendar_id, safe="")
        s_utc = ensure_utc(starts_at) or starts_at
        e_utc = ensure_utc(ends_at) or ends_at
        payload = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": s_utc.isoformat(), "timeZone": timezone_name},
            "end": {"dateTime": e_utc.isoformat(), "timeZone": timezone_name},
        }
        response = self._request("POST", f"/calendars/{encoded_cal}/events", json_body=payload)
        if not response.is_success:
            raise CalendarProviderError(
                f"Falha ao criar evento no Google Calendar (HTTP {response.status_code}): {response.text[:300]}"
            )
        created = response.json()
        event_id = (created.get("id") or "").strip()
        if not event_id:
            raise CalendarProviderError("Google Calendar não retornou ID do evento criado.")
        return CalendarEvent(
            event_id=event_id,
            calendar_id=self.calendar_id,
            summary=(created.get("summary") or summary).strip(),
            starts_at=s_utc,
            ends_at=e_utc,
            description=(created.get("description") or description).strip(),
            status=(created.get("status") or "confirmed").lower(),
        )

    def update_event_status_marker(self, event_id: str, marker: str) -> bool:
        cleaned_id = (event_id or "").strip()
        if not cleaned_id:
            return False
        encoded_cal = quote(self.calendar_id, safe="")
        encoded_ev = quote(cleaned_id, safe="")
        get_resp = self._request("GET", f"/calendars/{encoded_cal}/events/{encoded_ev}")
        if get_resp.status_code in {404, 410}:
            return False
        if not get_resp.is_success:
            logger.warning("Falha ao buscar evento %s para atualizar marcador: HTTP %s", cleaned_id, get_resp.status_code)
            return False
        item = get_resp.json()
        base_summary = _MARKER_PREFIX_RE.sub("", (item.get("summary") or "Consulta").strip()).strip()
        new_summary = f"{marker} {base_summary}".strip() if marker else base_summary
        patch_resp = self._request(
            "PATCH",
            f"/calendars/{encoded_cal}/events/{encoded_ev}",
            json_body={"summary": new_summary},
        )
        return patch_resp.is_success

    def cancel_event(self, event_id: str) -> bool:
        cleaned_id = (event_id or "").strip()
        if not cleaned_id:
            return True
        encoded_cal = quote(self.calendar_id, safe="")
        encoded_ev = quote(cleaned_id, safe="")
        resp = self._request("DELETE", f"/calendars/{encoded_cal}/events/{encoded_ev}")
        if resp.status_code in {200, 204, 404, 410}:
            return True
        logger.warning("Falha ao cancelar evento %s no Google Calendar: HTTP %s", cleaned_id, resp.status_code)
        return False

    def event_exists(self, event_id: str) -> bool:
        cleaned_id = (event_id or "").strip()
        if not cleaned_id:
            return False
        encoded_cal = quote(self.calendar_id, safe="")
        encoded_ev = quote(cleaned_id, safe="")
        resp = self._request("GET", f"/calendars/{encoded_cal}/events/{encoded_ev}")
        if resp.status_code in {404, 410}:
            return False
        if not resp.is_success:
            # Fail-open on transient errors so a temporary Google blip doesn't cancel reminders prematurely
            logger.warning("Erro transitório ao verificar evento %s no Google Calendar: HTTP %s", cleaned_id, resp.status_code)
            return True
        data = resp.json()
        return (data.get("status") or "").lower() != "cancelled"
