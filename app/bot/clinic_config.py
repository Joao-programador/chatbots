"""Clinic configuration models and YAML loader."""

import logging
import re
import unicodedata
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from app.config import BASE_DIR, settings

logger = logging.getLogger(__name__)
CLIENTS_DIR = BASE_DIR / "clients"
VALID_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+$")
TIME_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
WEEKDAY_KEYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_LABELS_PT: dict[str, str] = {
    "mon": "Segunda",
    "tue": "Terça",
    "wed": "Quarta",
    "thu": "Quinta",
    "fri": "Sexta",
    "sat": "Sábado",
    "sun": "Domingo",
}


def parse_notification_phones(raw: str | list[str] | None) -> list[str]:
    """Split comma/semicolon/newline-separated reception phones into deduplicated E.164 digit strings."""
    if raw is None:
        return []
    raw_items = raw if isinstance(raw, list) else re.split(r"[,;\n]+", str(raw))
    phones: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        base = str(item or "").split("@", 1)[0]
        digits = re.sub(r"\D", "", base)
        if digits and digits not in seen:
            seen.add(digits)
            phones.append(digits)
    return phones


def validate_notification_phones(raw: str) -> str:
    """Validate one or more reception WhatsApp numbers and return normalized comma-separated string."""
    tokens = [part.strip() for part in re.split(r"[,;\n]+", raw or "") if part.strip()]
    if not tokens:
        raise ValueError("Informe ao menos um telefone válido da recepção.")

    cleaned: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        digits = re.sub(r"\D", "", token.split("@", 1)[0])
        if len(digits) < 10 or len(digits) > 15:
            raise ValueError(
                f"Telefone da recepção inválido: '{token}'. Informe entre 10 e 15 dígitos (ex.: 5511999991111)."
            )
        if digits not in seen:
            seen.add(digits)
            cleaned.append(digits)
    return ", ".join(cleaned)


def _hhmm_to_minutes(value: str) -> int:
    """Convert validated HH:MM string into minutes since midnight."""
    match = TIME_HHMM_RE.match(value.strip())
    if not match:
        raise ValueError(f"Horário inválido '{value}'. Use o formato HH:MM (ex.: 08:00).")
    return int(match.group(1)) * 60 + int(match.group(2))


class DaySchedule(BaseModel):
    """Structured operating hours and optional lunch break for a single weekday."""

    enabled: bool = True
    start: str = "08:00"
    end: str = "18:00"
    break_start: str | None = None
    break_end: str | None = None

    @field_validator("start", "end", mode="before")
    @classmethod
    def _normalize_hhmm(cls, v: str | None) -> str:
        cleaned = (v or "").strip()
        if not TIME_HHMM_RE.match(cleaned):
            raise ValueError(f"Horário inválido '{cleaned}'. Use o formato HH:MM.")
        return cleaned

    @field_validator("break_start", "break_end", mode="before")
    @classmethod
    def _normalize_optional_hhmm(cls, v: str | None) -> str | None:
        cleaned = (v or "").strip()
        if not cleaned:
            return None
        if not TIME_HHMM_RE.match(cleaned):
            raise ValueError(f"Horário de intervalo inválido '{cleaned}'. Use HH:MM.")
        return cleaned

    @model_validator(mode="after")
    def _validate_interval(self) -> "DaySchedule":
        if not self.enabled:
            return self
        start_min = _hhmm_to_minutes(self.start)
        end_min = _hhmm_to_minutes(self.end)
        if start_min >= end_min:
            raise ValueError(f"Horário inicial ({self.start}) deve ser anterior ao final ({self.end}).")
        if (self.break_start is None) != (self.break_end is None):
            raise ValueError("Informe início e fim do intervalo de almoço ou deixe ambos vazios.")
        if self.break_start is not None and self.break_end is not None:
            b_start = _hhmm_to_minutes(self.break_start)
            b_end = _hhmm_to_minutes(self.break_end)
            if not (start_min < b_start < b_end < end_min):
                raise ValueError(
                    f"O intervalo ({self.break_start}-{self.break_end}) deve ficar dentro do expediente ({self.start}-{self.end})."
                )
        return self


def default_schedule_grid() -> dict[str, dict]:
    """Return default Brazilian clinic weekly schedule grid (Mon-Fri 08-18 w/ lunch, Sat 08-13, Sun off)."""
    return {
        "mon": {"enabled": True, "start": "08:00", "end": "18:00", "break_start": "12:00", "break_end": "13:00"},
        "tue": {"enabled": True, "start": "08:00", "end": "18:00", "break_start": "12:00", "break_end": "13:00"},
        "wed": {"enabled": True, "start": "08:00", "end": "18:00", "break_start": "12:00", "break_end": "13:00"},
        "thu": {"enabled": True, "start": "08:00", "end": "18:00", "break_start": "12:00", "break_end": "13:00"},
        "fri": {"enabled": True, "start": "08:00", "end": "18:00", "break_start": "12:00", "break_end": "13:00"},
        "sat": {"enabled": True, "start": "08:00", "end": "13:00", "break_start": None, "break_end": None},
        "sun": {"enabled": False, "start": "08:00", "end": "12:00", "break_start": None, "break_end": None},
    }


def normalize_schedule_grid(raw: dict | None) -> dict[str, dict]:
    """Normalize arbitrary or partial weekday schedule mappings into validated 7-day dictionaries."""
    defaults = default_schedule_grid()
    source = raw if isinstance(raw, dict) else {}
    normalized: dict[str, dict] = {}
    for day_key in WEEKDAY_KEYS:
        candidate = source.get(day_key)
        if isinstance(candidate, DaySchedule):
            normalized[day_key] = candidate.model_dump()
        elif isinstance(candidate, dict):
            merged = {**defaults[day_key], **candidate}
            normalized[day_key] = DaySchedule(**merged).model_dump()
        else:
            normalized[day_key] = dict(defaults[day_key])
    return normalized


class ServiceItem(BaseModel):
    """Represents a clinic service or procedure."""

    name: str = Field(description="Name of the service")
    description: str = Field(description="Short description of the service")
    price: float | None = Field(
        default=None,
        description="Price in BRL. If null/None, price is upon evaluation.",
    )
    duration_minutes: int | None = Field(
        default=None,
        ge=10,
        le=480,
        description="Optional appointment duration in minutes. Falls back to clinic default when null.",
    )


class ClinicInfo(BaseModel):
    """General information and operational rules of the clinic."""

    name: str
    address: str
    phone: str
    notification_phone: str
    business_hours: str
    tone_of_voice: str
    cancellation_policy: str
    additional_details: str = ""
    payment_methods: list[str] = Field(default_factory=list)
    notify_on_handoff: bool = True
    notify_on_qualified_lead: bool = True
    notify_on_booking_request: bool = True
    allow_simulator_notifications: bool = False
    notification_use_template_always: bool = False
    handoff_template_name: str = ""
    lead_template_name: str = ""
    booking_confirmation_template_name: str = ""
    reminder_template_name: str = ""
    template_language: str = "pt_BR"

    # Scheduling & Reminders (Phase 15)
    timezone: str = "America/Sao_Paulo"
    calendar_provider: Literal["internal", "google_calendar"] = "internal"
    google_calendar_id: str = ""
    default_slot_duration_minutes: int = Field(default=60, ge=10, le=480)
    min_booking_notice_minutes: int = Field(default=120, ge=0, le=10080)
    booking_horizon_days: int = Field(default=14, ge=1, le=90)
    schedule_grid: dict[str, DaySchedule] = Field(
        default_factory=lambda: {k: DaySchedule(**v) for k, v in default_schedule_grid().items()}
    )
    reminders_enabled: bool = True
    reminder_scope: Literal["all_calendar_events", "bot_only"] = "all_calendar_events"
    reminder_24h_enabled: bool = True
    reminder_24h_hours_before: int = Field(default=24, ge=1, le=168)
    reminder_2h_enabled: bool = True
    reminder_2h_hours_before: int = Field(default=2, ge=1, le=48)
    reminder_use_template_always: bool = True

    @field_validator("timezone", mode="before")
    @classmethod
    def _validate_timezone(cls, v: str | None) -> str:
        cleaned = (v or "").strip() or "America/Sao_Paulo"
        try:
            ZoneInfo(cleaned)
        except ZoneInfoNotFoundError as err:
            raise ValueError(f"Fuso horário IANA inválido: '{cleaned}'.") from err
        return cleaned

    @field_validator("schedule_grid", mode="before")
    @classmethod
    def _normalize_grid(cls, v: dict | None) -> dict[str, DaySchedule]:
        normalized = normalize_schedule_grid(v)
        return {k: DaySchedule(**d) for k, d in normalized.items()}

    @property
    def notification_phones(self) -> list[str]:
        """Return deduplicated list of reception phone numbers configured for active alerts."""
        return parse_notification_phones(self.notification_phone)


class ClinicConfig(BaseModel):
    """Complete clinic configuration loaded from clients/<name>.yaml."""

    clinic: ClinicInfo
    services: list[ServiceItem] = Field(default_factory=list)
    prohibited_topics: list[str] = Field(default_factory=list)


def load_clinic_config(yaml_path: Path | None = None) -> ClinicConfig:
    """Load and validate clinic configuration from a YAML file.

    Args:
        yaml_path: Optional custom path to YAML. Defaults to settings.client_yaml_path.

    Returns:
        Validated ClinicConfig object.

    Raises:
        FileNotFoundError: If the YAML file does not exist.
        ValueError: If YAML syntax or structure is invalid.
    """
    path = yaml_path or settings.client_yaml_path

    if not path.exists():
        raise FileNotFoundError(f"Clinic configuration file not found at: {path}")

    with open(path, "r", encoding="utf-8") as f:
        try:
            data = yaml.safe_load(f)
        except yaml.YAMLError as e:
            raise ValueError(f"Error parsing YAML file at {path}: {e}") from e

    if not isinstance(data, dict):
        raise TypeError(f"Invalid YAML content in {path}: expected a dictionary root.")

    return ClinicConfig(**data)


def list_available_clinics(clients_dir: Path | None = None) -> list[dict]:
    """List valid clinic configurations available under clients/*.yaml."""
    target_dir = clients_dir or CLIENTS_DIR
    if not target_dir.exists():
        return []

    clinics: list[dict] = []
    for yaml_file in sorted(target_dir.glob("*.yaml")):
        try:
            cfg = load_clinic_config(yaml_file)
            clinics.append(
                {
                    "slug": yaml_file.stem,
                    "name": cfg.clinic.name,
                    "phone": cfg.clinic.phone,
                    "services_count": len(cfg.services),
                    "is_active": yaml_file.stem == settings.active_client,
                }
            )
        except Exception as err:
            logger.warning("Ignorando configuração inválida em %s: %s", yaml_file.name, err)

    return clinics


def load_clinic_by_slug(slug: str, clients_dir: Path | None = None) -> ClinicConfig:
    """Safely load a clinic YAML by slug inside clients/ without allowing path traversal."""
    cleaned_slug = (slug or "").strip()
    if not VALID_SLUG_RE.match(cleaned_slug):
        raise ValueError(f"Slug de clínica inválido: {slug!r}")

    target_dir = (clients_dir or CLIENTS_DIR).resolve()
    candidate = (target_dir / f"{cleaned_slug}.yaml").resolve()
    if candidate.parent != target_dir or not candidate.exists():
        raise FileNotFoundError(f"Configuração de clínica não encontrada para slug: {cleaned_slug}")

    return load_clinic_config(candidate)


def slugify_clinic_name(name: str) -> str:
    """Convert an arbitrary clinic name into a safe slug matching VALID_SLUG_RE."""
    normalized = unicodedata.normalize("NFKD", (name or "").strip())
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_text).strip("_")
    return slug[:60] or "clinica"


def clinic_record_to_config(record) -> ClinicConfig:
    """Convert a ClinicModel ORM record into a validated ClinicConfig Pydantic model."""
    return ClinicConfig(
        clinic=ClinicInfo(
            name=record.name,
            address=record.address,
            phone=record.phone,
            notification_phone=record.notification_phone,
            business_hours=record.business_hours,
            tone_of_voice=record.tone_of_voice,
            cancellation_policy=record.cancellation_policy,
            additional_details=(getattr(record, "additional_details", None) or "").strip(),
            payment_methods=list(record.payment_methods or []),
            notify_on_handoff=bool(getattr(record, "notify_on_handoff", True)),
            notify_on_qualified_lead=bool(getattr(record, "notify_on_qualified_lead", True)),
            notify_on_booking_request=bool(getattr(record, "notify_on_booking_request", True)),
            allow_simulator_notifications=bool(getattr(record, "allow_simulator_notifications", False)),
            notification_use_template_always=bool(getattr(record, "notification_use_template_always", False)),
            handoff_template_name=(getattr(record, "handoff_template_name", None) or "").strip(),
            lead_template_name=(getattr(record, "lead_template_name", None) or "").strip(),
            booking_confirmation_template_name=(
                getattr(record, "booking_confirmation_template_name", None) or ""
            ).strip(),
            reminder_template_name=(getattr(record, "reminder_template_name", None) or "").strip(),
            template_language=(getattr(record, "template_language", None) or "pt_BR").strip() or "pt_BR",
            timezone=(getattr(record, "timezone", None) or "America/Sao_Paulo").strip() or "America/Sao_Paulo",
            calendar_provider=(getattr(record, "calendar_provider", None) or "internal").strip() or "internal",
            google_calendar_id=(getattr(record, "google_calendar_id", None) or "").strip(),
            default_slot_duration_minutes=int(getattr(record, "default_slot_duration_minutes", 60) or 60),
            min_booking_notice_minutes=int(
                getattr(record, "min_booking_notice_minutes", 120)
                if getattr(record, "min_booking_notice_minutes", None) is not None
                else 120
            ),
            booking_horizon_days=int(getattr(record, "booking_horizon_days", 14) or 14),
            schedule_grid=normalize_schedule_grid(getattr(record, "schedule_grid", None)),
            reminders_enabled=bool(getattr(record, "reminders_enabled", True)),
            reminder_scope=(getattr(record, "reminder_scope", None) or "all_calendar_events").strip()
            or "all_calendar_events",
            reminder_24h_enabled=bool(getattr(record, "reminder_24h_enabled", True)),
            reminder_24h_hours_before=int(getattr(record, "reminder_24h_hours_before", 24) or 24),
            reminder_2h_enabled=bool(getattr(record, "reminder_2h_enabled", True)),
            reminder_2h_hours_before=int(getattr(record, "reminder_2h_hours_before", 2) or 2),
            reminder_use_template_always=bool(getattr(record, "reminder_use_template_always", True)),
        ),
        services=[ServiceItem(**svc) for svc in (record.services or [])],
        prohibited_topics=list(record.prohibited_topics or []),
    )


def serialize_services(services: list[ServiceItem]) -> list[dict]:
    """Serialize ServiceItem models into JSON-friendly dictionaries."""
    return [
        {
            "name": s.name.strip(),
            "description": s.description.strip(),
            "price": float(s.price) if s.price is not None else None,
            "duration_minutes": int(s.duration_minutes) if s.duration_minutes is not None else None,
        }
        for s in services
    ]


def serialize_schedule_grid(grid: dict[str, DaySchedule] | dict[str, dict] | None) -> dict[str, dict]:
    """Serialize ClinicInfo.schedule_grid into a plain JSON-friendly 7-day dict."""
    return normalize_schedule_grid(grid)
