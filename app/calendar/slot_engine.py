"""Slot availability calculation, anti-hallucination validation, and calendar phone parsing."""

import re
import unicodedata
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.bot.clinic_config import WEEKDAY_KEYS, ClinicConfig, DaySchedule, default_schedule_grid
from app.calendar.base import BusyInterval, SlotOption
from app.db.models import ensure_utc

_WEEKDAY_SHORT_PT = ("Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom")
_TAGGED_PHONE_RE = re.compile(
    r"(?:tel(?:efone)?|whatsapp|whats|wpp|cel(?:ular)?|fone|contato)\s*[:=\-]?\s*(\+?\d[\d\s().\-]{8,20}\d)",
    re.IGNORECASE,
)
_GENERIC_BR_PHONE_RE = re.compile(r"(?:\+?55[\s\-]?)?(?:\(?\d{2}\)?[\s\-]?)(?:9\d{4}|\d{4})[\s\-]?\d{4}")
_EVENT_PREFIX_RE = re.compile(r"^(?:\[[^\]]+\]\s*)+")
_LABELED_PATIENT_RE = re.compile(r"paciente\s*[:=\-]\s*([^\n|;]+)", re.IGNORECASE)


def _strip_accents_lower(value: str | None) -> str:
    normalized = unicodedata.normalize("NFKD", (value or "").strip())
    return "".join(ch for ch in normalized if not unicodedata.combining(ch)).lower()


def resolve_service_duration(clinic_config: ClinicConfig, service_name: str | None) -> int:
    """Resolve appointment duration in minutes for a service, falling back to clinic default."""
    default_minutes = int(clinic_config.clinic.default_slot_duration_minutes or 60)
    target = _strip_accents_lower(service_name)
    if not target:
        return default_minutes

    # Exact match first, then substring match
    for svc in clinic_config.services:
        if _strip_accents_lower(svc.name) == target:
            return int(svc.duration_minutes or default_minutes)
    for svc in clinic_config.services:
        svc_norm = _strip_accents_lower(svc.name)
        if target in svc_norm or svc_norm in target:
            return int(svc.duration_minutes or default_minutes)
    return default_minutes


def format_slot_label_pt(starts_local: datetime) -> str:
    """Format a localized datetime as 'Ter 17/12 às 09:00'."""
    weekday_label = _WEEKDAY_SHORT_PT[starts_local.weekday()]
    return f"{weekday_label} {starts_local.strftime('%d/%m')} às {starts_local.strftime('%H:%M')}"


def _parse_hhmm(hhmm: str) -> time:
    hour_str, min_str = hhmm.strip().split(":", 1)
    return time(hour=int(hour_str), minute=int(min_str))


def is_slot_still_free(
    starts_at: datetime,
    ends_at: datetime,
    busy_intervals: list[BusyInterval],
) -> bool:
    """Return True when [starts_at, ends_at) does not overlap any busy interval."""
    s_utc = ensure_utc(starts_at) or starts_at
    e_utc = ensure_utc(ends_at) or ends_at
    for busy in busy_intervals:
        b_start = ensure_utc(busy.start) or busy.start
        b_end = ensure_utc(busy.end) or busy.end
        if s_utc < b_end and e_utc > b_start:
            return False
    return True


def compute_available_slots(
    clinic_config: ClinicConfig,
    busy_intervals: list[BusyInterval],
    *,
    service_name: str | None = None,
    now_utc: datetime | None = None,
    max_slots: int = 6,
    step_minutes: int = 30,
) -> list[SlotOption]:
    """Compute verified available appointment slots crossing clinic schedule grid, notice window, and busy events."""
    current_utc = ensure_utc(now_utc) or datetime.now(timezone.utc)
    tz = ZoneInfo(clinic_config.clinic.timezone or "America/Sao_Paulo")
    current_local = current_utc.astimezone(tz)

    duration_minutes = resolve_service_duration(clinic_config, service_name)
    notice_minutes = int(clinic_config.clinic.min_booking_notice_minutes or 0)
    horizon_days = int(clinic_config.clinic.booking_horizon_days or 14)
    earliest_utc = current_utc + timedelta(minutes=notice_minutes)

    grid = clinic_config.clinic.schedule_grid or {
        k: DaySchedule(**v) for k, v in default_schedule_grid().items()
    }
    granularity = max(10, min(step_minutes, duration_minutes) if duration_minutes < step_minutes else step_minutes)

    slots: list[SlotOption] = []
    start_date = current_local.date()

    for day_offset in range(horizon_days + 1):
        day_date = start_date + timedelta(days=day_offset)
        day_key = WEEKDAY_KEYS[day_date.weekday()]
        day_cfg = grid.get(day_key)
        if day_cfg is None or not day_cfg.enabled:
            continue

        day_start_local = datetime.combine(day_date, _parse_hhmm(day_cfg.start), tzinfo=tz)
        day_end_local = datetime.combine(day_date, _parse_hhmm(day_cfg.end), tzinfo=tz)

        work_blocks: list[tuple[datetime, datetime]] = []
        if day_cfg.break_start and day_cfg.break_end:
            b_start_local = datetime.combine(day_date, _parse_hhmm(day_cfg.break_start), tzinfo=tz)
            b_end_local = datetime.combine(day_date, _parse_hhmm(day_cfg.break_end), tzinfo=tz)
            work_blocks.append((day_start_local, b_start_local))
            work_blocks.append((b_end_local, day_end_local))
        else:
            work_blocks.append((day_start_local, day_end_local))

        for block_start, block_end in work_blocks:
            cursor = block_start
            while cursor + timedelta(minutes=duration_minutes) <= block_end:
                cand_end_local = cursor + timedelta(minutes=duration_minutes)
                cand_start_utc = cursor.astimezone(timezone.utc)
                cand_end_utc = cand_end_local.astimezone(timezone.utc)

                if cand_start_utc >= earliest_utc and is_slot_still_free(
                    cand_start_utc,
                    cand_end_utc,
                    busy_intervals,
                ):
                    slots.append(
                        SlotOption(
                            starts_at=cand_start_utc,
                            ends_at=cand_end_utc,
                            label=format_slot_label_pt(cursor),
                            iso_key=cursor.isoformat(timespec="minutes"),
                            duration_minutes=duration_minutes,
                        )
                    )
                    if len(slots) >= max_slots:
                        return slots

                cursor += timedelta(minutes=granularity)

    return slots


def _normalize_br_phone_digits(raw_candidate: str) -> str | None:
    """Normalize a Brazilian or E.164 phone candidate into digit-only WhatsApp ID."""
    digits = re.sub(r"\D", "", raw_candidate or "")
    if len(digits) in {10, 11}:
        return f"55{digits}"
    if 12 <= len(digits) <= 15:
        return digits
    return None


def extract_phone_from_calendar_event(summary: str | None, description: str | None) -> str | None:
    """Extract patient WhatsApp digits from manual Google Calendar event summary or description."""
    combined = f"{summary or ''}\n{description or ''}".strip()
    if not combined:
        return None

    tagged_match = _TAGGED_PHONE_RE.search(combined)
    if tagged_match:
        normalized = _normalize_br_phone_digits(tagged_match.group(1))
        if normalized:
            return normalized

    generic_match = _GENERIC_BR_PHONE_RE.search(combined)
    if generic_match:
        normalized = _normalize_br_phone_digits(generic_match.group(0))
        if normalized:
            return normalized

    return None


def extract_patient_name_from_calendar_event(summary: str | None, description: str | None) -> str | None:
    """Best-effort extraction of patient display name from a manual Google Calendar event."""
    if description:
        labeled = _LABELED_PATIENT_RE.search(description)
        if labeled:
            cleaned = labeled.group(1).strip()
            if cleaned:
                return cleaned[:120]

    cleaned_summary = _EVENT_PREFIX_RE.sub("", (summary or "").strip()).strip()
    if not cleaned_summary:
        return None
    if " - " in cleaned_summary:
        parts = [p.strip() for p in cleaned_summary.split(" - ") if p.strip()]
        if len(parts) >= 2:
            # Prefer non-numeric trailing part (e.g. "Limpeza - Maria Silva")
            for candidate in reversed(parts):
                if not re.fullmatch(r"[\d\s()+.\-]+", candidate):
                    return candidate[:120]
    return cleaned_summary[:120]
