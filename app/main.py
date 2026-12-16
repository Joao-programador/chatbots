"""Main FastAPI application entrypoint."""

import asyncio
import hmac
import json
import logging
import math
import re
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.auth import (
    MIN_PASSWORD_LENGTH,
    AuthContext,
    UnauthenticatedError,
    clear_session_cookie,
    create_login_csrf_token,
    create_user_session,
    ensure_bootstrap_admin,
    get_login_csrf_cookie_name,
    get_optional_auth,
    get_request_db,
    hash_password,
    login_attempt_limiter,
    register_session_factory_getter,
    require_admin,
    require_csrf,
    require_user,
    revoke_all_user_sessions,
    revoke_request_session,
    set_session_cookie,
    verify_login_csrf,
    verify_user_credentials,
)
from app.bot.clinic_config import (
    WEEKDAY_KEYS,
    ClinicConfig,
    ClinicInfo,
    ServiceItem,
    clinic_record_to_config,
    default_schedule_grid,
    list_available_clinics,
    load_clinic_by_slug,
    normalize_schedule_grid,
    serialize_schedule_grid,
    slugify_clinic_name,
    validate_notification_phones,
)
from app.bot.handoff import is_reactivation_command
from app.bot.orchestrator import ConversationOrchestrator
from app.calendar.base import CalendarProviderError
from app.calendar.factory import get_service_account_email
from app.config import settings
from app.db.database import SessionLocal, engine, init_db
from app.db.models import ClinicModel, ConversationModel, UserModel, ensure_utc
from app.db.repository import ChatbotRepository
from app.services.export_service import export_leads_to_csv
from app.services.guide_service import (
    build_live_rules_snapshot,
    build_onboarding_playbook,
    build_roadmap_timeline,
    list_guide_documents,
    load_guide_document,
)
from app.services.lead_service import (
    HANDOFF_REASON_LABELS,
    NotificationDispatchSummary,
    NotificationService,
    PendingNotification,
    mask_phone,
)
from app.services.reminder_service import ReminderService
from app.services.scheduling_service import SchedulingService, format_appointment_datetime_pt
from app.whatsapp.base import WhatsAppGateway
from app.whatsapp.debouncer import MessageDebouncer
from app.whatsapp.factory import get_whatsapp_gateway
from app.whatsapp.meta import MetaCloudGateway
from app.whatsapp.meta_parser import extract_meta_statuses, parse_meta_webhook, verify_meta_signature
from app.whatsapp.parser import ParsedWebhookMessage, parse_evolution_webhook

if not logging.getLogger().handlers:
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(levelname)s: %(name)s - %(message)s",
    )

logger = logging.getLogger(__name__)
_recent_meta_events: deque[dict] = deque(maxlen=25)
register_session_factory_getter(lambda: SessionLocal)


def _record_meta_event(kind: str, **details) -> None:
    """Record non-secret WhatsApp/Meta diagnostic events in a bounded ring buffer without PII or raw clinical text."""
    sanitized = {}
    for key, val in details.items():
        if key in {"text", "reply_preview", "content", "body"}:
            continue
        if key in {"to_phone", "sender", "recipient_id"} and isinstance(val, str):
            sanitized[key] = mask_phone(val)
        else:
            sanitized[key] = val
    _recent_meta_events.appendleft(
        {
            "ts": datetime.now(timezone.utc).isoformat(),
            "kind": kind,
            **sanitized,
        }
    )


async def _reminder_scheduler_loop() -> None:
    """Periodic fail-safe background sweep syncing calendar events and dispatching 24h/2h reminders."""
    interval = max(15, int(settings.reminder_poll_interval_seconds or 300))
    while True:
        await asyncio.sleep(interval)
        db = SessionLocal()
        try:
            await ReminderService().run_due_reminders(
                db=db,
                gateway_resolver=_resolve_gateway_for_phone_number_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            logger.warning("Erro na varredura periódica de lembretes: %s", err)
        finally:
            db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle events: initialize database tables, seed YAML clinics, and start reminder scheduler."""
    init_db()
    db = SessionLocal()
    try:
        ChatbotRepository(db).sync_yaml_clinics_to_db(
            active_slug=settings.active_client,
            default_phone_number_id=settings.meta_phone_number_id,
        )
        ensure_bootstrap_admin(db)
    finally:
        db.close()

    scheduler_task: asyncio.Task | None = None
    if settings.reminder_scheduler_enabled and settings.environment != "test":
        scheduler_task = asyncio.create_task(_reminder_scheduler_loop())

    try:
        yield
    finally:
        if scheduler_task is not None:
            scheduler_task.cancel()
            await asyncio.gather(scheduler_task, return_exceptions=True)


# Create FastAPI instance
_is_prod_startup = settings.environment == "production"
app = FastAPI(
    title="Clinic WhatsApp Bot API",
    description="MVP de Chatbot com IA para atendimento de clínicas estéticas e odontológicas.",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=None if _is_prod_startup else "/docs",
    redoc_url=None if _is_prod_startup else "/redoc",
    openapi_url=None if _is_prod_startup else "/openapi.json",
)


@app.middleware("http")
async def block_prod_docs_middleware(request: Request, call_next):
    """Disable OpenAPI docs dynamically in production and enforce standard HTTP security headers."""
    if settings.environment == "production" and request.url.path in {
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
        "/openapi.json",
    }:
        response = PlainTextResponse("Not Found", status_code=404)
    else:
        response = await call_next(request)

    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if settings.environment == "production":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        response.headers.setdefault(
            "Content-Security-Policy",
            "frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'",
        )
    return response


@app.exception_handler(UnauthenticatedError)
async def handle_unauthenticated_error(request: Request, exc: UnauthenticatedError):
    """Handle unauthenticated requests cleanly for browser redirects, HTMX, and API clients."""
    if exc.is_htmx:
        return HTMLResponse("", status_code=401, headers={"HX-Redirect": "/login"})
    if exc.prefer_redirect:
        return RedirectResponse(url="/login", status_code=303)
    return JSONResponse({"detail": "Authentication required."}, status_code=401)

# Setup Jinja2 template directory
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["mask_phone"] = mask_phone

# Global orchestrator and WhatsApp components
web_orchestrator = ConversationOrchestrator()
_clinic_orchestrators: dict[str, ConversationOrchestrator] = {
    settings.active_client: web_orchestrator,
}
whatsapp_gateway = get_whatsapp_gateway()
debouncer = MessageDebouncer(delay_seconds=2.0)


def _ensure_clinics_seeded(repo: ChatbotRepository) -> None:
    """Seed YAML clinics into DB lazily if clinics table is empty (covers test clients)."""
    if not repo.list_clinics():
        repo.sync_yaml_clinics_to_db(
            active_slug=settings.active_client,
            default_phone_number_id=settings.meta_phone_number_id,
        )


def _clinic_model_to_form_data(record: ClinicModel) -> dict:
    """Convert a ClinicModel record into template-friendly form data."""
    services_rows = []
    for svc in record.services or []:
        price = svc.get("price")
        duration = svc.get("duration_minutes")
        services_rows.append(
            {
                "name": svc.get("name", ""),
                "description": svc.get("description", ""),
                "price_mode": "eval" if price is None else "fixed",
                "price_str": "" if price is None else f"{float(price):.2f}",
                "duration_str": "" if duration is None else str(int(duration)),
            }
        )
    if not services_rows:
        services_rows.append({"name": "", "description": "", "price_mode": "eval", "price_str": "", "duration_str": ""})

    return {
        "slug": record.slug,
        "name": record.name,
        "address": record.address,
        "phone": record.phone,
        "notification_phone": record.notification_phone,
        "business_hours": record.business_hours,
        "tone_of_voice": record.tone_of_voice,
        "cancellation_policy": record.cancellation_policy,
        "additional_details": getattr(record, "additional_details", None) or "",
        "payment_methods_text": "\n".join(record.payment_methods or []),
        "prohibited_topics_text": "\n".join(record.prohibited_topics or []),
        "meta_phone_number_id": record.meta_phone_number_id or "",
        "notify_on_handoff": bool(getattr(record, "notify_on_handoff", True)),
        "notify_on_qualified_lead": bool(getattr(record, "notify_on_qualified_lead", True)),
        "notify_on_booking_request": bool(getattr(record, "notify_on_booking_request", True)),
        "allow_simulator_notifications": bool(getattr(record, "allow_simulator_notifications", False)),
        "notification_use_template_always": bool(getattr(record, "notification_use_template_always", False)),
        "handoff_template_name": getattr(record, "handoff_template_name", None) or "",
        "lead_template_name": getattr(record, "lead_template_name", None) or "",
        "booking_confirmation_template_name": getattr(record, "booking_confirmation_template_name", None) or "",
        "reminder_template_name": getattr(record, "reminder_template_name", None) or "",
        "template_language": getattr(record, "template_language", None) or "pt_BR",
        "timezone": getattr(record, "timezone", None) or "America/Sao_Paulo",
        "calendar_provider": getattr(record, "calendar_provider", None) or "internal",
        "google_calendar_id": getattr(record, "google_calendar_id", None) or "",
        "default_slot_duration_minutes": int(getattr(record, "default_slot_duration_minutes", 60) or 60),
        "min_booking_notice_minutes": int(
            getattr(record, "min_booking_notice_minutes", 120)
            if getattr(record, "min_booking_notice_minutes", None) is not None
            else 120
        ),
        "booking_horizon_days": int(getattr(record, "booking_horizon_days", 14) or 14),
        "schedule_grid": normalize_schedule_grid(getattr(record, "schedule_grid", None)),
        "reminders_enabled": bool(getattr(record, "reminders_enabled", True)),
        "reminder_scope": getattr(record, "reminder_scope", None) or "all_calendar_events",
        "reminder_24h_enabled": bool(getattr(record, "reminder_24h_enabled", True)),
        "reminder_24h_hours_before": int(getattr(record, "reminder_24h_hours_before", 24) or 24),
        "reminder_2h_enabled": bool(getattr(record, "reminder_2h_enabled", True)),
        "reminder_2h_hours_before": int(getattr(record, "reminder_2h_hours_before", 2) or 2),
        "reminder_use_template_always": bool(getattr(record, "reminder_use_template_always", True)),
        "is_active": bool(record.is_active),
        "is_default": bool(record.is_default),
        "services": services_rows,
    }


def _empty_clinic_form_data() -> dict:
    """Default form state for creating a new clinic via the UI."""
    return {
        "slug": "",
        "name": "",
        "address": "",
        "phone": "",
        "notification_phone": "",
        "business_hours": "Segunda a Sexta, das 08h às 18h.",
        "tone_of_voice": "Cordial, acolhedor, objetivo e profissional.",
        "cancellation_policy": "Avisar com no mínimo 24 horas de antecedência.",
        "additional_details": "",
        "payment_methods_text": "Pix\nCartão de crédito\nCartão de débito",
        "prohibited_topics_text": (
            "Diagnósticos médicos ou odontológicos\n"
            "Prescrição de medicamentos\n"
            "Garantia de resultados definitivos"
        ),
        "meta_phone_number_id": "",
        "notify_on_handoff": True,
        "notify_on_qualified_lead": True,
        "notify_on_booking_request": True,
        "allow_simulator_notifications": False,
        "notification_use_template_always": False,
        "handoff_template_name": "",
        "lead_template_name": "",
        "booking_confirmation_template_name": "",
        "reminder_template_name": "",
        "template_language": settings.meta_template_language or "pt_BR",
        "timezone": "America/Sao_Paulo",
        "calendar_provider": "internal",
        "google_calendar_id": "",
        "default_slot_duration_minutes": 60,
        "min_booking_notice_minutes": 120,
        "booking_horizon_days": 14,
        "schedule_grid": default_schedule_grid(),
        "reminders_enabled": True,
        "reminder_scope": "all_calendar_events",
        "reminder_24h_enabled": True,
        "reminder_24h_hours_before": 24,
        "reminder_2h_enabled": True,
        "reminder_2h_hours_before": 2,
        "reminder_use_template_always": True,
        "is_active": True,
        "is_default": False,
        "services": [
            {"name": "", "description": "", "price_mode": "eval", "price_str": "", "duration_str": ""},
        ],
    }


def _parse_lines_or_commas(raw: str) -> list[str]:
    """Split multiline or comma-separated UI text into clean non-empty items."""
    items: list[str] = []
    for line in (raw or "").splitlines():
        for chunk in line.split(","):
            cleaned = chunk.strip()
            if cleaned:
                items.append(cleaned)
    return items


def _extract_scheduling_form_payload(raw_form) -> dict:
    """Extract scheduling grid, calendar provider, and reminder options from submitted FormData."""
    submitted = str(raw_form.get("scheduling_form_submitted", "")) == "1"
    defaults = default_schedule_grid()

    def _form_bool(key: str, default_val: bool) -> bool:
        if key in raw_form:
            return str(raw_form.get(key)).lower() in {"true", "1", "yes", "on"}
        return False if submitted else default_val

    def _form_int(key: str, default_val: int) -> int:
        raw = str(raw_form.get(key, "")).strip()
        if not raw:
            return default_val
        try:
            return int(raw)
        except ValueError as err:
            raise ValueError(f"Valor numérico inválido em '{key}': '{raw}'.") from err

    has_grid_keys = any(f"schedule_start_{d}" in raw_form or f"schedule_enabled_{d}" in raw_form for d in WEEKDAY_KEYS)
    if submitted or has_grid_keys:
        raw_grid = {}
        for day_key in WEEKDAY_KEYS:
            d_def = defaults[day_key]
            enabled = (
                str(raw_form.get(f"schedule_enabled_{day_key}", "")).lower() in {"true", "1", "yes", "on"}
                if f"schedule_enabled_{day_key}" in raw_form
                else (False if submitted else d_def["enabled"])
            )
            raw_grid[day_key] = {
                "enabled": enabled,
                "start": str(raw_form.get(f"schedule_start_{day_key}", d_def["start"])).strip() or d_def["start"],
                "end": str(raw_form.get(f"schedule_end_{day_key}", d_def["end"])).strip() or d_def["end"],
                "break_start": str(raw_form.get(f"schedule_break_start_{day_key}", "")).strip() or None
                if f"schedule_break_start_{day_key}" in raw_form
                else d_def["break_start"],
                "break_end": str(raw_form.get(f"schedule_break_end_{day_key}", "")).strip() or None
                if f"schedule_break_end_{day_key}" in raw_form
                else d_def["break_end"],
            }
    else:
        raw_grid = defaults

    return {
        "timezone": str(raw_form.get("timezone", "America/Sao_Paulo")).strip() or "America/Sao_Paulo",
        "calendar_provider": str(raw_form.get("calendar_provider", "internal")).strip() or "internal",
        "google_calendar_id": str(raw_form.get("google_calendar_id", "")).strip(),
        "default_slot_duration_minutes": _form_int("default_slot_duration_minutes", 60),
        "min_booking_notice_minutes": _form_int("min_booking_notice_minutes", 120),
        "booking_horizon_days": _form_int("booking_horizon_days", 14),
        "raw_schedule_grid": raw_grid,
        "reminders_enabled": _form_bool("reminders_enabled", True),
        "reminder_scope": str(raw_form.get("reminder_scope", "all_calendar_events")).strip() or "all_calendar_events",
        "reminder_24h_enabled": _form_bool("reminder_24h_enabled", True),
        "reminder_24h_hours_before": _form_int("reminder_24h_hours_before", 24),
        "reminder_2h_enabled": _form_bool("reminder_2h_enabled", True),
        "reminder_2h_hours_before": _form_int("reminder_2h_hours_before", 2),
        "reminder_use_template_always": _form_bool("reminder_use_template_always", True),
        "booking_confirmation_template_name": str(raw_form.get("booking_confirmation_template_name", "")).strip(),
        "reminder_template_name": str(raw_form.get("reminder_template_name", "")).strip(),
    }


def _parse_clinic_form(
    *,
    name: str,
    slug: str,
    address: str,
    phone: str,
    notification_phone: str,
    business_hours: str,
    tone_of_voice: str,
    cancellation_policy: str,
    additional_details: str = "",
    payment_methods_text: str,
    prohibited_topics_text: str,
    meta_phone_number_id: str,
    notify_on_handoff: bool = True,
    notify_on_qualified_lead: bool = True,
    notify_on_booking_request: bool = True,
    allow_simulator_notifications: bool = False,
    notification_use_template_always: bool = False,
    handoff_template_name: str = "",
    lead_template_name: str = "",
    template_language: str = "pt_BR",
    notification_form_submitted: str = "",
    is_active_raw: str,
    is_default_raw: bool,
    service_name: list[str],
    service_description: list[str],
    service_price_mode: list[str],
    service_price: list[str],
    service_duration_minutes: list[str] | None = None,
    scheduling_payload: dict | None = None,
    force_slug: str | None = None,
) -> tuple[str, ClinicConfig, str | None, bool, bool, dict]:
    """Validate and convert clinic form fields into ClinicConfig + metadata."""
    resolved_slug = force_slug or (slug.strip() or slugify_clinic_name(name))
    if not force_slug and len(resolved_slug) > 50:
        raise ValueError("Slug da clínica deve ter no máximo 50 caracteres.")
    is_active = str(is_active_raw).lower() in {"true", "1", "yes", "on"}
    if notification_form_submitted != "1":
        # Preserve default-on notification toggles when programmatic callers omit browser checkboxes
        notify_on_handoff = True if notify_on_handoff is None else notify_on_handoff
        notify_on_qualified_lead = True if notify_on_qualified_lead is None else notify_on_qualified_lead
        notify_on_booking_request = True if notify_on_booking_request is None else notify_on_booking_request

    durations_in = service_duration_minutes or []
    row_count = max(
        len(service_name),
        len(service_description),
        len(service_price_mode),
        len(service_price),
        len(durations_in),
    )
    services_form_rows: list[dict] = []
    parsed_services: list[ServiceItem] = []

    for idx in range(row_count):
        s_name = service_name[idx].strip() if idx < len(service_name) else ""
        s_desc = service_description[idx].strip() if idx < len(service_description) else ""
        s_mode = service_price_mode[idx].strip() if idx < len(service_price_mode) else "eval"
        s_price = service_price[idx].strip() if idx < len(service_price) else ""
        s_dur_raw = durations_in[idx].strip() if idx < len(durations_in) else ""

        if not s_name and not s_desc and not s_price:
            continue

        services_form_rows.append(
            {
                "name": s_name,
                "description": s_desc,
                "price_mode": "eval" if s_mode == "eval" else "fixed",
                "price_str": "" if s_mode == "eval" else s_price,
                "duration_str": s_dur_raw,
            }
        )

        if not s_name or not s_desc:
            raise ValueError("Cada serviço deve informar nome e descrição.")

        if s_mode == "eval":
            parsed_price = None
        else:
            if not s_price:
                raise ValueError(f"Informe o valor em R$ para '{s_name}' ou marque 'Sob avaliação'.")
            try:
                parsed_price = float(s_price.replace("R$", "").replace(",", ".").strip())
            except ValueError as err:
                raise ValueError(f"Valor inválido para '{s_name}': '{s_price}'.") from err
            if not math.isfinite(parsed_price) or parsed_price <= 0:
                raise ValueError(f"O valor do serviço '{s_name}' deve ser maior que zero e finito.")

        parsed_dur: int | None = None
        if s_dur_raw:
            try:
                parsed_dur = int(s_dur_raw)
            except ValueError as err:
                raise ValueError(f"Duração inválida para '{s_name}': '{s_dur_raw}'.") from err
            if parsed_dur < 10 or parsed_dur > 480:
                raise ValueError(f"A duração do serviço '{s_name}' deve ficar entre 10 e 480 minutos.")

        parsed_services.append(
            ServiceItem(name=s_name, description=s_desc, price=parsed_price, duration_minutes=parsed_dur)
        )

    if not services_form_rows:
        services_form_rows = [{"name": "", "description": "", "price_mode": "eval", "price_str": "", "duration_str": ""}]

    sched = scheduling_payload or _extract_scheduling_form_payload({})
    form_snapshot = {
        "slug": resolved_slug,
        "name": name.strip(),
        "address": address.strip(),
        "phone": phone.strip(),
        "notification_phone": notification_phone.strip(),
        "business_hours": business_hours.strip(),
        "tone_of_voice": tone_of_voice.strip(),
        "cancellation_policy": cancellation_policy.strip(),
        "additional_details": (additional_details or "").strip(),
        "payment_methods_text": payment_methods_text,
        "prohibited_topics_text": prohibited_topics_text,
        "meta_phone_number_id": meta_phone_number_id.strip(),
        "notify_on_handoff": bool(notify_on_handoff),
        "notify_on_qualified_lead": bool(notify_on_qualified_lead),
        "notify_on_booking_request": bool(notify_on_booking_request),
        "allow_simulator_notifications": bool(allow_simulator_notifications),
        "notification_use_template_always": bool(notification_use_template_always),
        "handoff_template_name": handoff_template_name.strip(),
        "lead_template_name": lead_template_name.strip(),
        "booking_confirmation_template_name": sched["booking_confirmation_template_name"],
        "reminder_template_name": sched["reminder_template_name"],
        "template_language": template_language.strip() or "pt_BR",
        "timezone": sched["timezone"],
        "calendar_provider": sched["calendar_provider"],
        "google_calendar_id": sched["google_calendar_id"],
        "default_slot_duration_minutes": sched["default_slot_duration_minutes"],
        "min_booking_notice_minutes": sched["min_booking_notice_minutes"],
        "booking_horizon_days": sched["booking_horizon_days"],
        "schedule_grid": sched["raw_schedule_grid"],
        "reminders_enabled": sched["reminders_enabled"],
        "reminder_scope": sched["reminder_scope"],
        "reminder_24h_enabled": sched["reminder_24h_enabled"],
        "reminder_24h_hours_before": sched["reminder_24h_hours_before"],
        "reminder_2h_enabled": sched["reminder_2h_enabled"],
        "reminder_2h_hours_before": sched["reminder_2h_hours_before"],
        "reminder_use_template_always": sched["reminder_use_template_always"],
        "is_active": is_active,
        "is_default": bool(is_default_raw),
        "services": services_form_rows,
    }

    if not parsed_services:
        raise ValueError("Cadastre pelo menos um serviço para a clínica.")

    required_checks = [
        ("Nome da clínica", form_snapshot["name"]),
        ("Endereço", form_snapshot["address"]),
        ("Telefone público", form_snapshot["phone"]),
        ("Telefone da recepção", form_snapshot["notification_phone"]),
        ("Horário de funcionamento", form_snapshot["business_hours"]),
        ("Tom de voz", form_snapshot["tone_of_voice"]),
        ("Política de cancelamento", form_snapshot["cancellation_policy"]),
    ]
    for label, val in required_checks:
        if not val:
            raise ValueError(f"O campo '{label}' é obrigatório.")

    normalized_notif_phones = validate_notification_phones(form_snapshot["notification_phone"])
    form_snapshot["notification_phone"] = normalized_notif_phones

    payments = _parse_lines_or_commas(payment_methods_text)
    prohibited = [line.strip() for line in (prohibited_topics_text or "").splitlines() if line.strip()]

    try:
        normalized_grid = serialize_schedule_grid(sched["raw_schedule_grid"])
        form_snapshot["schedule_grid"] = normalized_grid
        config = ClinicConfig(
            clinic=ClinicInfo(
                name=form_snapshot["name"],
                address=form_snapshot["address"],
                phone=form_snapshot["phone"],
                notification_phone=normalized_notif_phones,
                business_hours=form_snapshot["business_hours"],
                tone_of_voice=form_snapshot["tone_of_voice"],
                cancellation_policy=form_snapshot["cancellation_policy"],
                additional_details=form_snapshot["additional_details"],
                payment_methods=payments,
                notify_on_handoff=bool(notify_on_handoff),
                notify_on_qualified_lead=bool(notify_on_qualified_lead),
                notify_on_booking_request=bool(notify_on_booking_request),
                allow_simulator_notifications=bool(allow_simulator_notifications),
                notification_use_template_always=bool(notification_use_template_always),
                handoff_template_name=form_snapshot["handoff_template_name"],
                lead_template_name=form_snapshot["lead_template_name"],
                booking_confirmation_template_name=form_snapshot["booking_confirmation_template_name"],
                reminder_template_name=form_snapshot["reminder_template_name"],
                template_language=form_snapshot["template_language"],
                timezone=form_snapshot["timezone"],
                calendar_provider=form_snapshot["calendar_provider"],
                google_calendar_id=form_snapshot["google_calendar_id"],
                default_slot_duration_minutes=form_snapshot["default_slot_duration_minutes"],
                min_booking_notice_minutes=form_snapshot["min_booking_notice_minutes"],
                booking_horizon_days=form_snapshot["booking_horizon_days"],
                schedule_grid=normalized_grid,
                reminders_enabled=form_snapshot["reminders_enabled"],
                reminder_scope=form_snapshot["reminder_scope"],
                reminder_24h_enabled=form_snapshot["reminder_24h_enabled"],
                reminder_24h_hours_before=form_snapshot["reminder_24h_hours_before"],
                reminder_2h_enabled=form_snapshot["reminder_2h_enabled"],
                reminder_2h_hours_before=form_snapshot["reminder_2h_hours_before"],
                reminder_use_template_always=form_snapshot["reminder_use_template_always"],
            ),
            services=parsed_services,
            prohibited_topics=prohibited,
        )
    except ValidationError as err:
        friendly_errors = [
            f"{'.'.join(str(part) for part in item.get('loc', ()))}: {item.get('msg', 'valor inválido')}"
            for item in err.errors()
        ]
        summary = "; ".join(friendly_errors[:5]) or "verifique os campos obrigatórios."
        raise ValueError(f"Dados da clínica inválidos: {summary}") from err

    return (
        resolved_slug,
        config,
        form_snapshot["meta_phone_number_id"] or None,
        is_active,
        bool(is_default_raw),
        form_snapshot,
    )


def _load_clinic_config_for_slug(slug: str, db: Session | None = None) -> ClinicConfig:
    """Resolve ClinicConfig from database first, falling back to YAML."""
    close_db = db is None
    if db is None:
        db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        _ensure_clinics_seeded(repo)
        record = repo.get_clinic_by_slug(slug)
        if record is not None:
            return clinic_record_to_config(record)
    finally:
        if close_db:
            db.close()
    return load_clinic_by_slug(slug)


def _get_orchestrator_with_config(slug: str, cfg: ClinicConfig) -> ConversationOrchestrator:
    """Get or cache a persistent orchestrator per slug preserving 2-turn counters without mutating active instances."""
    if slug == settings.active_client and web_orchestrator.session_factory is not SessionLocal:
        return web_orchestrator

    existing = _clinic_orchestrators.get(slug)
    if existing is None or existing.clinic_config != cfg:
        new_orch = ConversationOrchestrator(
            clinic_config=cfg,
            llm_provider=web_orchestrator.llm_provider,
            session_factory=web_orchestrator.session_factory,
            lead_service=web_orchestrator.lead_service,
            rate_limiter=web_orchestrator.rate_limiter,
        )
        if existing is not None:
            new_orch.consecutive_unrecognized = existing.consecutive_unrecognized
        elif slug == settings.active_client:
            new_orch.consecutive_unrecognized = web_orchestrator.consecutive_unrecognized
        _clinic_orchestrators[slug] = new_orch
    return _clinic_orchestrators[slug]


def _get_orchestrator_and_config_for_slug(
    clinic_slug: str | None,
    db: Session | None = None,
) -> tuple[ConversationOrchestrator, ClinicConfig]:
    """Return (ConversationOrchestrator, ClinicConfig) for the requested clinic slug (DB or YAML)."""
    slug = (clinic_slug or settings.active_client).strip() or settings.active_client
    cfg = _load_clinic_config_for_slug(slug, db=db)
    return _get_orchestrator_with_config(slug, cfg), cfg


def _get_orchestrator_for_slug(clinic_slug: str | None, db: Session | None = None) -> ConversationOrchestrator:
    """Return ConversationOrchestrator for the requested clinic slug (DB or YAML)."""
    orchestrator, _ = _get_orchestrator_and_config_for_slug(clinic_slug, db=db)
    return orchestrator


def _resolve_clinic_filter(clinic: str | None, available_clinics: list[dict]) -> str | None:
    """Accept either clinic display name or slug and normalize to clinic_name."""
    cleaned = (clinic or "").strip()
    if not cleaned:
        return None
    for item in available_clinics:
        if cleaned == item["slug"]:
            return item["name"]
    return cleaned


def _list_clinic_choices(repo: ChatbotRepository) -> list[dict]:
    """Return unified clinic entries from DB (and YAML fallback only for agency_admin)."""
    _ensure_clinics_seeded(repo)
    db_clinics = repo.list_clinics()
    if db_clinics:
        return [
            {
                "slug": c.slug,
                "name": c.name,
                "phone": c.phone,
                "services_count": len(c.services or []),
                "is_active": c.is_active,
                "is_default": c.is_default,
                "meta_phone_number_id": c.meta_phone_number_id,
            }
            for c in db_clinics
        ]
    if repo.scope is not None and not repo.scope.is_admin:
        return []
    return list_available_clinics()


def _build_runtime_health(*, is_agency_admin: bool = True) -> dict:
    """Build non-secret infrastructure and Meta event summary scoped cleanly to caller privilege."""
    dialect = engine.dialect.name
    if dialect == "postgresql":
        db_label = "PostgreSQL (Nuvem)"
    elif dialect == "sqlite":
        db_label = "SQLite (Local)"
    else:
        db_label = dialect.title()

    if not is_agency_admin:
        return {
            "db_label": db_label,
            "whatsapp_provider": type(whatsapp_gateway).__name__,
            "meta_app_secret_set": bool(settings.meta_app_secret),
            "meta_events_count": 0,
            "meta_failed_count": 0,
            "latest_meta_event": None,
        }

    events = list(_recent_meta_events)
    failed_count = sum(
        1
        for ev in events
        if (ev.get("kind") == "outbound_result" and ev.get("success") is False)
        or (ev.get("kind") == "meta_status" and (ev.get("status") == "failed" or ev.get("errors")))
    )
    latest_event = None
    if events:
        raw_latest = events[0]
        latest_event = {
            "kind": raw_latest.get("kind"),
            "ts": raw_latest.get("ts"),
            "error": raw_latest.get("error") or (str(raw_latest.get("errors")) if raw_latest.get("errors") else None),
            "target": mask_phone(raw_latest.get("to_phone") or raw_latest.get("sender")),
        }

    fallbacks = [m for m in settings.gemini_fallback_list if m != settings.gemini_model]
    return {
        "environment": settings.environment,
        "database_label": db_label,
        "whatsapp_provider": type(whatsapp_gateway).__name__,
        "gemini_model": settings.gemini_model,
        "gemini_fallbacks": fallbacks,
        "meta_events_count": len(events),
        "meta_failed_count": failed_count,
        "latest_meta_event": latest_event,
    }


@app.get("/health", response_class=JSONResponse)
def health_check() -> dict:
    """Health check endpoint (minimal payload in production to avoid leaking stack metadata)."""
    if settings.environment == "production":
        return {"status": "ok"}
    return {
        "status": "ok",
        "app": "clinic-whatsapp-bot",
        "version": "0.1.0",
        "environment": settings.environment,
        "active_client": settings.active_client,
        "llm_provider": settings.llm_provider,
        "gemini_model": settings.gemini_model,
        "gemini_fallback_models": [m for m in settings.gemini_fallback_list if m != settings.gemini_model],
        "whatsapp_provider": type(whatsapp_gateway).__name__,
    }


def _scoped_clinic_filter(
    auth: AuthContext,
    requested_clinic: str | None,
    available_clinics: list[dict],
) -> str | None:
    """Resolve clinic display name filter while locking clinic_operator users to their own clinic."""
    if not auth.is_agency_admin:
        return auth.scope.clinic_name
    return _resolve_clinic_filter(requested_clinic, available_clinics)


def _render_users_manager(
    request: Request,
    db: Session,
    auth: AuthContext,
    *,
    status_message: str | None = None,
    error_message: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """Render HTMX partial listing panel users and clinic assignment choices."""
    users = db.query(UserModel).order_by(UserModel.id.asc()).all()
    clinics = ChatbotRepository(db).list_clinics()
    return templates.TemplateResponse(
        request=request,
        name="partials/users_manager.html",
        context={
            "users": users,
            "clinics": clinics,
            "current_user_id": auth.user.id,
            "status_message": status_message,
            "error_message": error_message,
        },
        status_code=status_code,
    )


def _render_login_page(
    request: Request,
    *,
    error_message: str | None = None,
    username: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    """Render login page issuing a fresh pre-login double-submit CSRF cookie and hidden token."""
    csrf_val = create_login_csrf_token()
    resp = templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "error_message": error_message,
            "username": username,
            "login_csrf_token": csrf_val,
        },
        status_code=status_code,
    )
    resp.set_cookie(
        key=get_login_csrf_cookie_name(),
        value=csrf_val,
        max_age=1800,
        httponly=True,
        secure=(settings.environment == "production"),
        samesite="lax",
        path="/",
    )
    return resp


@app.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    auth: AuthContext | None = Depends(get_optional_auth),
):
    """Render login form or redirect already authenticated users to dashboard."""
    if auth is not None:
        return RedirectResponse(url="/", status_code=303)
    return _render_login_page(request)


@app.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form("", max_length=80),
    password: str = Form(""),
    csrf_token: str = Form("", alias="_csrf_token"),
    db: Session = Depends(get_request_db),
):
    """Authenticate user with pre-login CSRF, IP+user rate limiting, scrypt, and DB session."""
    cleaned_user = username.strip()
    if not verify_login_csrf(request, csrf_token):
        return _render_login_page(
            request,
            error_message="Sessão de login expirada ou inválida. Tente novamente.",
            username=cleaned_user,
            status_code=403,
        )

    client_ip = request.client.host if request.client else "unknown"
    ip_user_key = f"ip_user:{client_ip}:{cleaned_user.lower()}"
    user_key = f"user:{cleaned_user.lower()}"
    blocked_ip_user, retry_ip = login_attempt_limiter.is_blocked(ip_user_key, max_attempts=5)
    blocked_user, retry_user = login_attempt_limiter.is_blocked(user_key, max_attempts=10)
    if blocked_ip_user or blocked_user:
        retry_after = max(retry_ip, retry_user)
        return _render_login_page(
            request,
            error_message=f"Muitas tentativas inválidas. Aguarde {retry_after} segundos.",
            username=cleaned_user,
            status_code=429,
        )

    user = db.query(UserModel).filter(UserModel.username == cleaned_user).first()
    if (
        user is None
        and cleaned_user
        and cleaned_user == (settings.admin_username or "").strip()
        and (settings.admin_password_hash or "").strip()
    ):
        user = ensure_bootstrap_admin(db)

    if not verify_user_credentials(password, user):
        login_attempt_limiter.record_failure(ip_user_key)
        login_attempt_limiter.record_failure(user_key)
        return _render_login_page(
            request,
            error_message="Usuário ou senha inválidos.",
            username=cleaned_user,
            status_code=401,
        )

    login_attempt_limiter.clear(ip_user_key)
    login_attempt_limiter.clear(user_key)
    raw_token, _ = create_user_session(db, user)
    response = RedirectResponse(url="/", status_code=303)
    response.delete_cookie(
        key=get_login_csrf_cookie_name(),
        httponly=True,
        secure=(settings.environment == "production"),
        samesite="lax",
        path="/",
    )
    set_session_cookie(response, raw_token)
    return response


@app.post("/logout")
def logout_submit(
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Revoke current session in database and clear authentication cookie."""
    revoke_request_session(request, db)
    response = RedirectResponse(url="/login", status_code=303)
    clear_session_cookie(response)
    return response


@app.get("/", response_class=HTMLResponse)
def home(
    request: Request,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_request_db),
):
    """Operational dashboard rendered with Python + Jinja2 + HTMX + Tailwind CSS."""
    if not auth.is_agency_admin and auth.scope.clinic_id is None:
        raise HTTPException(status_code=403, detail="Operador sem clínica vinculada.")
    repo = ChatbotRepository(db, scope=auth.scope)
    _ensure_clinics_seeded(repo)
    db_clinics = repo.list_clinics()
    available_clinics = _list_clinic_choices(repo)
    clinic_names = sorted({c["name"] for c in available_clinics} | set(repo.list_clinic_names()))

    if auth.is_agency_admin:
        default_clinic = repo.get_default_clinic()
        users = db.query(UserModel).order_by(UserModel.id.asc()).all()
    else:
        default_clinic = db_clinics[0] if db_clinics else None
        users = []

    selected_slug = default_clinic.slug if default_clinic else (auth.scope.clinic_slug or settings.active_client)
    form_data = _clinic_model_to_form_data(default_clinic) if (auth.is_agency_admin and default_clinic) else _empty_clinic_form_data()

    scoped_clinic_name = None if auth.is_agency_admin else auth.scope.clinic_name
    metrics = repo.get_agency_metrics(clinic_name=scoped_clinic_name, exclude_sandbox=True)
    notification_logs = repo.list_notification_logs(clinic_name=scoped_clinic_name, exclude_sandbox=True, limit=20)
    conversations = repo.list_conversations(clinic_name=scoped_clinic_name, exclude_sandbox=True, limit=50)
    initial_detail = repo.get_conversation_detail(conversations[0]["id"]) if conversations else None
    leads = repo.list_leads(clinic_name=scoped_clinic_name, exclude_sandbox=True)
    lead_notif_map = repo.get_latest_lead_notification_status_map([lead.id for lead in leads])
    pending_appointments_count = repo.count_pending_appointments(clinic_name=scoped_clinic_name, include_sandbox=False)
    runtime = _build_runtime_health(is_agency_admin=auth.is_agency_admin)

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "version": "0.1.0",
            "environment": settings.environment,
            "active_client": selected_slug,
            "llm_provider": settings.llm_provider,
            "gemini_model": settings.gemini_model,
            "available_clinics": available_clinics,
            "clinics": db_clinics,
            "clinic_names": clinic_names,
            "clinic_cfg": clinic_record_to_config(default_clinic) if default_clinic else web_orchestrator.clinic_config,
            "clinic_slug": selected_slug,
            "selected_slug": selected_slug,
            "form_data": form_data,
            "service_account_email": get_service_account_email(),
            "is_new": default_clinic is None,
            "status_message": None,
            "error_message": None,
            "form_error": None,
            "metrics": metrics,
            "notification_logs": notification_logs,
            "runtime": runtime,
            "conversations": conversations,
            "selected_id": conversations[0]["id"] if conversations else None,
            "detail": initial_detail,
            "leads": leads,
            "lead_notif_map": lead_notif_map,
            "pending_appointments_count": pending_appointments_count,
            "include_sandbox": False,
            "status_filter": "all",
            "handoff_labels": HANDOFF_REASON_LABELS,
            "auth_user": auth.user,
            "is_agency_admin": auth.is_agency_admin,
            "csrf_token": auth.csrf_token,
            "users": users,
            "current_user_id": auth.user.id,
        },
    )


@app.get("/dashboard/overview", response_class=HTMLResponse)
def dashboard_overview_partial(
    request: Request,
    clinic: str | None = None,
    include_sandbox: bool = False,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_request_db),
):
    """Return HTMX partial with real runtime health and filtered operational metrics."""
    repo = ChatbotRepository(db, scope=auth.scope)
    available_clinics = _list_clinic_choices(repo)
    clinic_name = _scoped_clinic_filter(auth, clinic, available_clinics)
    metrics = repo.get_agency_metrics(
        clinic_name=clinic_name,
        exclude_sandbox=not include_sandbox,
    )
    notification_logs = repo.list_notification_logs(
        clinic_name=clinic_name,
        exclude_sandbox=not include_sandbox,
        limit=20,
    )
    return templates.TemplateResponse(
        request=request,
        name="partials/overview.html",
        context={
            "metrics": metrics,
            "notification_logs": notification_logs,
            "runtime": _build_runtime_health(is_agency_admin=auth.is_agency_admin),
            "include_sandbox": include_sandbox,
            "handoff_labels": HANDOFF_REASON_LABELS,
        },
    )


@app.get("/dashboard/conversations", response_class=HTMLResponse)
def dashboard_conversations_partial(
    request: Request,
    clinic: str | None = None,
    status: str = "all",
    include_sandbox: bool = False,
    selected_id: int | None = None,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_request_db),
):
    """Return HTMX partial listing conversations with handoff prioritization."""
    repo = ChatbotRepository(db, scope=auth.scope)
    available_clinics = _list_clinic_choices(repo)
    clinic_name = _scoped_clinic_filter(auth, clinic, available_clinics)
    conversations = repo.list_conversations(
        clinic_name=clinic_name,
        status=status,
        exclude_sandbox=not include_sandbox,
        limit=50,
    )
    return templates.TemplateResponse(
        request=request,
        name="partials/conversations_list.html",
        context={
            "conversations": conversations,
            "selected_id": selected_id,
            "status_filter": status,
            "include_sandbox": include_sandbox,
            "handoff_labels": HANDOFF_REASON_LABELS,
        },
    )


@app.get("/dashboard/conversations/{conversation_id}", response_class=HTMLResponse)
def dashboard_conversation_detail_partial(
    request: Request,
    conversation_id: int,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_request_db),
):
    """Return HTMX partial showing full message history and lead summary for a conversation."""
    repo = ChatbotRepository(db, scope=auth.scope)
    detail = repo.get_conversation_detail(conversation_id)
    status_code = 200 if detail else 404
    return templates.TemplateResponse(
        request=request,
        name="partials/conversation_detail.html",
        context={
            "detail": detail,
            "reactivated": False,
            "context_reset": False,
            "handoff_labels": HANDOFF_REASON_LABELS,
        },
        status_code=status_code,
    )


@app.post("/dashboard/conversations/{conversation_id}/reactivate", response_class=HTMLResponse)
def dashboard_reactivate_conversation(
    request: Request,
    conversation_id: int,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Reactivate a paused/handed-off conversation back to bot control with 1 click."""
    repo = ChatbotRepository(db, scope=auth.scope)
    conv = repo.reactivate_conversation(conversation_id)
    if not conv:
        return templates.TemplateResponse(
            request=request,
            name="partials/conversation_detail.html",
            context={
                "detail": None,
                "reactivated": False,
                "context_reset": False,
                "handoff_labels": HANDOFF_REASON_LABELS,
            },
            status_code=404,
        )

    for orch in [*_clinic_orchestrators.values(), web_orchestrator]:
        with orch._unrecognized_lock:
            if conv.session_id in orch.consecutive_unrecognized:
                orch.consecutive_unrecognized[conv.session_id] = 0

    detail = repo.get_conversation_detail(conversation_id)
    response = templates.TemplateResponse(
        request=request,
        name="partials/conversation_detail.html",
        context={
            "detail": detail,
            "reactivated": True,
            "context_reset": False,
            "handoff_labels": HANDOFF_REASON_LABELS,
        },
    )
    response.headers["HX-Trigger"] = "refreshDashboard"
    return response


@app.post("/dashboard/conversations/{conversation_id}/reset-context", response_class=HTMLResponse)
def dashboard_reset_conversation_context(
    request: Request,
    conversation_id: int,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Reset the LLM context window for a conversation while preserving audit logs and opted_out status."""
    repo = ChatbotRepository(db, scope=auth.scope)
    conv = repo.reset_conversation_context(conversation_id)
    if not conv:
        return templates.TemplateResponse(
            request=request,
            name="partials/conversation_detail.html",
            context={
                "detail": None,
                "reactivated": False,
                "context_reset": False,
                "handoff_labels": HANDOFF_REASON_LABELS,
            },
            status_code=404,
        )

    for orch in [*_clinic_orchestrators.values(), web_orchestrator]:
        with orch._unrecognized_lock:
            if conv.session_id in orch.consecutive_unrecognized:
                orch.consecutive_unrecognized[conv.session_id] = 0

    detail = repo.get_conversation_detail(conversation_id)
    response = templates.TemplateResponse(
        request=request,
        name="partials/conversation_detail.html",
        context={
            "detail": detail,
            "reactivated": False,
            "context_reset": True,
            "handoff_labels": HANDOFF_REASON_LABELS,
        },
    )
    response.headers["HX-Trigger"] = "refreshDashboard"
    return response


@app.get("/dashboard/clinic-info", response_class=HTMLResponse)
def dashboard_clinic_info_partial(
    request: Request,
    clinic_slug: str | None = None,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_request_db),
):
    """Return HTMX partial displaying read-only clinic configuration from DB or YAML."""
    if not auth.is_agency_admin:
        if not auth.scope.clinic_slug:
            raise HTTPException(status_code=403, detail="Operador sem clínica vinculada.")
        if clinic_slug and clinic_slug.strip() != auth.scope.clinic_slug:
            raise HTTPException(status_code=403, detail="Acesso negado às regras de outra clínica.")
        target_slug = auth.scope.clinic_slug
    else:
        target_slug = (clinic_slug or settings.active_client).strip() or settings.active_client

    try:
        clinic_cfg = _load_clinic_config_for_slug(target_slug, db=db)
        error_message = None
    except (ValueError, FileNotFoundError) as err:
        clinic_cfg = None
        error_message = str(err)

    return templates.TemplateResponse(
        request=request,
        name="partials/clinic_inspector.html",
        context={
            "clinic_cfg": clinic_cfg,
            "clinic_slug": target_slug,
            "error_message": error_message,
        },
        status_code=200 if clinic_cfg else 404,
    )


def _build_fallback_form_snapshot(
    *,
    slug: str,
    name: str,
    address: str,
    phone: str,
    notification_phone: str,
    business_hours: str,
    tone_of_voice: str,
    cancellation_policy: str,
    additional_details: str = "",
    payment_methods_text: str,
    prohibited_topics_text: str,
    meta_phone_number_id: str,
    notify_on_handoff: bool = True,
    notify_on_qualified_lead: bool = True,
    notify_on_booking_request: bool = True,
    allow_simulator_notifications: bool = False,
    notification_use_template_always: bool = False,
    handoff_template_name: str = "",
    lead_template_name: str = "",
    template_language: str = "pt_BR",
    is_active: str,
    is_default: bool,
    service_name: list[str],
    service_description: list[str],
    service_price_mode: list[str],
    service_price: list[str],
    service_duration_minutes: list[str] | None = None,
    scheduling_payload: dict | None = None,
) -> dict:
    """Preserve user-entered clinic form fields when returning a 422 validation error."""
    durations_in = service_duration_minutes or []
    row_count = max(1, len(service_name), len(service_description))
    sched = scheduling_payload or _extract_scheduling_form_payload({})
    return {
        "slug": slug.strip(),
        "name": name.strip(),
        "address": address.strip(),
        "phone": phone.strip(),
        "notification_phone": notification_phone.strip(),
        "business_hours": business_hours.strip(),
        "tone_of_voice": tone_of_voice.strip(),
        "cancellation_policy": cancellation_policy.strip(),
        "additional_details": (additional_details or "").strip(),
        "payment_methods_text": payment_methods_text,
        "prohibited_topics_text": prohibited_topics_text,
        "meta_phone_number_id": meta_phone_number_id.strip(),
        "notify_on_handoff": bool(notify_on_handoff),
        "notify_on_qualified_lead": bool(notify_on_qualified_lead),
        "notify_on_booking_request": bool(notify_on_booking_request),
        "allow_simulator_notifications": bool(allow_simulator_notifications),
        "notification_use_template_always": bool(notification_use_template_always),
        "handoff_template_name": handoff_template_name.strip(),
        "lead_template_name": lead_template_name.strip(),
        "booking_confirmation_template_name": sched["booking_confirmation_template_name"],
        "reminder_template_name": sched["reminder_template_name"],
        "template_language": template_language.strip() or "pt_BR",
        "timezone": sched["timezone"],
        "calendar_provider": sched["calendar_provider"],
        "google_calendar_id": sched["google_calendar_id"],
        "default_slot_duration_minutes": sched["default_slot_duration_minutes"],
        "min_booking_notice_minutes": sched["min_booking_notice_minutes"],
        "booking_horizon_days": sched["booking_horizon_days"],
        "schedule_grid": sched["raw_schedule_grid"],
        "reminders_enabled": sched["reminders_enabled"],
        "reminder_scope": sched["reminder_scope"],
        "reminder_24h_enabled": sched["reminder_24h_enabled"],
        "reminder_24h_hours_before": sched["reminder_24h_hours_before"],
        "reminder_2h_enabled": sched["reminder_2h_enabled"],
        "reminder_2h_hours_before": sched["reminder_2h_hours_before"],
        "reminder_use_template_always": sched["reminder_use_template_always"],
        "is_active": str(is_active).lower() in {"true", "1", "yes", "on"},
        "is_default": bool(is_default),
        "services": [
            {
                "name": service_name[i] if i < len(service_name) else "",
                "description": service_description[i] if i < len(service_description) else "",
                "price_mode": service_price_mode[i] if i < len(service_price_mode) else "eval",
                "price_str": service_price[i] if i < len(service_price) else "",
                "duration_str": durations_in[i] if i < len(durations_in) else "",
            }
            for i in range(row_count)
        ],
    }


def _render_clinics_manager(
    request: Request,
    repo: ChatbotRepository,
    *,
    selected_slug: str | None = None,
    form_data: dict | None = None,
    is_new: bool = False,
    status_message: str | None = None,
    error_message: str | None = None,
    form_error: str | None = None,
    status_code: int = 200,
    trigger_refresh: bool = False,
) -> HTMLResponse:
    """Render clinics manager partial and optionally trigger global dropdown/dashboard refresh."""
    _ensure_clinics_seeded(repo)
    clinics = repo.list_clinics()
    if form_data is None and clinics:
        target = repo.get_clinic_by_slug(selected_slug) if selected_slug else clinics[0]
        target = target or clinics[0]
        selected_slug = target.slug
        form_data = _clinic_model_to_form_data(target)
        is_new = False

    response = templates.TemplateResponse(
        request=request,
        name="partials/clinics_manager.html",
        context={
            "clinics": clinics,
            "selected_slug": selected_slug,
            "form_data": form_data,
            "service_account_email": get_service_account_email(),
            "is_new": is_new,
            "status_message": status_message,
            "error_message": error_message,
            "form_error": form_error,
        },
        status_code=status_code,
    )
    if trigger_refresh:
        response.headers["HX-Trigger"] = "clinicsUpdated, refreshDashboard"
    return response


@app.get("/dashboard/clinics", response_class=HTMLResponse)
def dashboard_clinics_list(
    request: Request,
    selected_slug: str | None = None,
    auth: AuthContext = Depends(require_admin),
    db: Session = Depends(get_request_db),
):
    """Render persisted clinics manager and active editor form."""
    repo = ChatbotRepository(db, scope=auth.scope)
    return _render_clinics_manager(request, repo, selected_slug=selected_slug)


@app.get("/dashboard/clinics/new", response_class=HTMLResponse)
def dashboard_clinics_new_form(
    request: Request,
    auth: AuthContext = Depends(require_admin),
):
    """Render blank form to create a new clinic via UI."""
    return templates.TemplateResponse(
        request=request,
        name="partials/clinic_form.html",
        context={
            "form_data": _empty_clinic_form_data(),
            "service_account_email": get_service_account_email(),
            "is_new": True,
            "form_error": None,
        },
    )


@app.get("/dashboard/clinics/{slug}/edit", response_class=HTMLResponse)
def dashboard_clinics_edit_form(
    request: Request,
    slug: str,
    auth: AuthContext = Depends(require_admin),
    db: Session = Depends(get_request_db),
):
    """Render pre-filled form to edit an existing clinic in DB."""
    repo = ChatbotRepository(db, scope=auth.scope)
    _ensure_clinics_seeded(repo)
    record = repo.get_clinic_by_slug(slug)
    if not record:
        return HTMLResponse(
            '<div role="alert" class="p-3 rounded-lg bg-rose-950 border border-rose-800 text-xs text-rose-200">Clínica não encontrada.</div>',
            status_code=404,
        )
    return templates.TemplateResponse(
        request=request,
        name="partials/clinic_form.html",
        context={
            "form_data": _clinic_model_to_form_data(record),
            "service_account_email": get_service_account_email(),
            "is_new": False,
            "form_error": None,
        },
    )


@app.post("/dashboard/clinics", response_class=HTMLResponse)
async def dashboard_create_clinic(
    request: Request,
    name: str = Form(""),
    slug: str = Form(""),
    address: str = Form(""),
    phone: str = Form(""),
    notification_phone: str = Form(""),
    business_hours: str = Form(""),
    tone_of_voice: str = Form(""),
    cancellation_policy: str = Form(""),
    additional_details: str = Form(""),
    payment_methods_text: str = Form(""),
    prohibited_topics_text: str = Form(""),
    meta_phone_number_id: str = Form(""),
    notification_form_submitted: str = Form(""),
    notify_on_handoff: bool | None = Form(default=None),
    notify_on_qualified_lead: bool | None = Form(default=None),
    notify_on_booking_request: bool | None = Form(default=None),
    allow_simulator_notifications: bool = Form(default=False),
    notification_use_template_always: bool = Form(default=False),
    handoff_template_name: str = Form(""),
    lead_template_name: str = Form(""),
    template_language: str = Form("pt_BR"),
    is_active: str = Form("true"),
    is_default: bool = Form(default=False),
    service_name: list[str] = Form(default=[]),
    service_description: list[str] = Form(default=[]),
    service_price_mode: list[str] = Form(default=[]),
    service_price: list[str] = Form(default=[]),
    service_duration_minutes: list[str] = Form(default=[]),
    auth: AuthContext = Depends(require_admin),
    _csrf: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Create a new clinic directly from the web dashboard and persist in DB."""
    repo = ChatbotRepository(db, scope=auth.scope)
    _ensure_clinics_seeded(repo)
    raw_form = await request.form()
    resolved_handoff = bool(notify_on_handoff) if notification_form_submitted == "1" else (True if notify_on_handoff is None else notify_on_handoff)
    resolved_lead = bool(notify_on_qualified_lead) if notification_form_submitted == "1" else (True if notify_on_qualified_lead is None else notify_on_qualified_lead)
    resolved_booking_req = (
        bool(notify_on_booking_request)
        if notification_form_submitted == "1"
        else (True if notify_on_booking_request is None else notify_on_booking_request)
    )
    sched_payload = None
    try:
        sched_payload = _extract_scheduling_form_payload(raw_form)
        resolved_slug, config, phone_id, active_flag, default_flag, snapshot = _parse_clinic_form(
            name=name,
            slug=slug,
            address=address,
            phone=phone,
            notification_phone=notification_phone,
            business_hours=business_hours,
            tone_of_voice=tone_of_voice,
            cancellation_policy=cancellation_policy,
            additional_details=additional_details,
            payment_methods_text=payment_methods_text,
            prohibited_topics_text=prohibited_topics_text,
            meta_phone_number_id=meta_phone_number_id,
            notify_on_handoff=resolved_handoff,
            notify_on_qualified_lead=resolved_lead,
            notify_on_booking_request=resolved_booking_req,
            allow_simulator_notifications=allow_simulator_notifications,
            notification_use_template_always=notification_use_template_always,
            handoff_template_name=handoff_template_name,
            lead_template_name=lead_template_name,
            template_language=template_language,
            notification_form_submitted=notification_form_submitted,
            is_active_raw=is_active,
            is_default_raw=is_default,
            service_name=service_name,
            service_description=service_description,
            service_price_mode=service_price_mode,
            service_price=service_price,
            service_duration_minutes=service_duration_minutes,
            scheduling_payload=sched_payload,
        )
        created = repo.create_clinic(
            slug=resolved_slug,
            config=config,
            meta_phone_number_id=phone_id,
            is_active=active_flag,
            is_default=default_flag,
        )
    except ValueError as err:
        fallback_snapshot = _build_fallback_form_snapshot(
            slug=slug,
            name=name,
            address=address,
            phone=phone,
            notification_phone=notification_phone,
            business_hours=business_hours,
            tone_of_voice=tone_of_voice,
            cancellation_policy=cancellation_policy,
            additional_details=additional_details,
            payment_methods_text=payment_methods_text,
            prohibited_topics_text=prohibited_topics_text,
            meta_phone_number_id=meta_phone_number_id,
            notify_on_handoff=resolved_handoff,
            notify_on_qualified_lead=resolved_lead,
            notify_on_booking_request=resolved_booking_req,
            allow_simulator_notifications=allow_simulator_notifications,
            notification_use_template_always=notification_use_template_always,
            handoff_template_name=handoff_template_name,
            lead_template_name=lead_template_name,
            template_language=template_language,
            is_active=is_active,
            is_default=is_default,
            service_name=service_name,
            service_description=service_description,
            service_price_mode=service_price_mode,
            service_price=service_price,
            service_duration_minutes=service_duration_minutes,
            scheduling_payload=sched_payload,
        )
        return _render_clinics_manager(
            request,
            repo,
            form_data=fallback_snapshot,
            is_new=True,
            form_error=str(err),
            status_code=422,
        )

    _get_orchestrator_with_config(created.slug, clinic_record_to_config(created))
    return _render_clinics_manager(
        request,
        repo,
        selected_slug=created.slug,
        form_data=_clinic_model_to_form_data(created),
        is_new=False,
        status_message=f"Clínica '{created.name}' cadastrada com sucesso e pronta para atendimento!",
        trigger_refresh=True,
    )


@app.post("/dashboard/clinics/{slug}", response_class=HTMLResponse)
async def dashboard_update_clinic(
    request: Request,
    slug: str,
    name: str = Form(""),
    address: str = Form(""),
    phone: str = Form(""),
    notification_phone: str = Form(""),
    business_hours: str = Form(""),
    tone_of_voice: str = Form(""),
    cancellation_policy: str = Form(""),
    additional_details: str = Form(""),
    payment_methods_text: str = Form(""),
    prohibited_topics_text: str = Form(""),
    meta_phone_number_id: str = Form(""),
    notification_form_submitted: str = Form(""),
    notify_on_handoff: bool | None = Form(default=None),
    notify_on_qualified_lead: bool | None = Form(default=None),
    notify_on_booking_request: bool | None = Form(default=None),
    allow_simulator_notifications: bool = Form(default=False),
    notification_use_template_always: bool = Form(default=False),
    handoff_template_name: str = Form(""),
    lead_template_name: str = Form(""),
    template_language: str = Form("pt_BR"),
    is_active: str = Form("true"),
    is_default: bool = Form(default=False),
    service_name: list[str] = Form(default=[]),
    service_description: list[str] = Form(default=[]),
    service_price_mode: list[str] = Form(default=[]),
    service_price: list[str] = Form(default=[]),
    service_duration_minutes: list[str] = Form(default=[]),
    auth: AuthContext = Depends(require_admin),
    _csrf: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Update an existing clinic in DB directly from the web dashboard."""
    repo = ChatbotRepository(db, scope=auth.scope)
    _ensure_clinics_seeded(repo)
    raw_form = await request.form()
    resolved_handoff = bool(notify_on_handoff) if notification_form_submitted == "1" else (True if notify_on_handoff is None else notify_on_handoff)
    resolved_lead = bool(notify_on_qualified_lead) if notification_form_submitted == "1" else (True if notify_on_qualified_lead is None else notify_on_qualified_lead)
    resolved_booking_req = (
        bool(notify_on_booking_request)
        if notification_form_submitted == "1"
        else (True if notify_on_booking_request is None else notify_on_booking_request)
    )
    sched_payload = None
    try:
        sched_payload = _extract_scheduling_form_payload(raw_form)
        _, config, phone_id, active_flag, default_flag, _ = _parse_clinic_form(
            name=name,
            slug=slug,
            address=address,
            phone=phone,
            notification_phone=notification_phone,
            business_hours=business_hours,
            tone_of_voice=tone_of_voice,
            cancellation_policy=cancellation_policy,
            additional_details=additional_details,
            payment_methods_text=payment_methods_text,
            prohibited_topics_text=prohibited_topics_text,
            meta_phone_number_id=meta_phone_number_id,
            notify_on_handoff=resolved_handoff,
            notify_on_qualified_lead=resolved_lead,
            notify_on_booking_request=resolved_booking_req,
            allow_simulator_notifications=allow_simulator_notifications,
            notification_use_template_always=notification_use_template_always,
            handoff_template_name=handoff_template_name,
            lead_template_name=lead_template_name,
            template_language=template_language,
            notification_form_submitted=notification_form_submitted,
            is_active_raw=is_active,
            is_default_raw=is_default,
            service_name=service_name,
            service_description=service_description,
            service_price_mode=service_price_mode,
            service_price=service_price,
            service_duration_minutes=service_duration_minutes,
            scheduling_payload=sched_payload,
            force_slug=slug,
        )
        updated = repo.update_clinic(
            slug=slug,
            config=config,
            meta_phone_number_id=phone_id,
            is_active=active_flag,
            is_default=default_flag,
        )
    except FileNotFoundError as err:
        return _render_clinics_manager(request, repo, error_message=str(err), status_code=404)
    except ValueError as err:
        fallback_snapshot = _build_fallback_form_snapshot(
            slug=slug,
            name=name,
            address=address,
            phone=phone,
            notification_phone=notification_phone,
            business_hours=business_hours,
            tone_of_voice=tone_of_voice,
            cancellation_policy=cancellation_policy,
            additional_details=additional_details,
            payment_methods_text=payment_methods_text,
            prohibited_topics_text=prohibited_topics_text,
            meta_phone_number_id=meta_phone_number_id,
            notify_on_handoff=resolved_handoff,
            notify_on_qualified_lead=resolved_lead,
            notify_on_booking_request=resolved_booking_req,
            allow_simulator_notifications=allow_simulator_notifications,
            notification_use_template_always=notification_use_template_always,
            handoff_template_name=handoff_template_name,
            lead_template_name=lead_template_name,
            template_language=template_language,
            is_active=is_active,
            is_default=is_default,
            service_name=service_name,
            service_description=service_description,
            service_price_mode=service_price_mode,
            service_price=service_price,
            service_duration_minutes=service_duration_minutes,
            scheduling_payload=sched_payload,
        )
        return _render_clinics_manager(
            request,
            repo,
            selected_slug=slug,
            form_data=fallback_snapshot,
            is_new=False,
            form_error=str(err),
            status_code=422,
        )

    _get_orchestrator_with_config(updated.slug, clinic_record_to_config(updated))
    return _render_clinics_manager(
        request,
        repo,
        selected_slug=updated.slug,
        form_data=_clinic_model_to_form_data(updated),
        is_new=False,
        status_message=f"Alterações de '{updated.name}' salvas e aplicadas em tempo real!",
        trigger_refresh=True,
    )


@app.post("/dashboard/clinics/{slug}/toggle-active", response_class=HTMLResponse)
def dashboard_toggle_clinic_active(
    request: Request,
    slug: str,
    auth: AuthContext = Depends(require_admin),
    _csrf: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Activate or deactivate a clinic from the web dashboard."""
    repo = ChatbotRepository(db, scope=auth.scope)
    _ensure_clinics_seeded(repo)
    try:
        updated = repo.toggle_clinic_active(slug)
    except FileNotFoundError as err:
        return _render_clinics_manager(request, repo, error_message=str(err), status_code=404)
    except ValueError as err:
        return _render_clinics_manager(request, repo, selected_slug=slug, error_message=str(err), status_code=422)

    state_label = "ativada" if updated.is_active else "desativada"
    return _render_clinics_manager(
        request,
        repo,
        selected_slug=updated.slug,
        status_message=f"Clínica '{updated.name}' {state_label}.",
        trigger_refresh=True,
    )


@app.post("/dashboard/clinics/{slug}/set-default", response_class=HTMLResponse)
def dashboard_set_default_clinic(
    request: Request,
    slug: str,
    auth: AuthContext = Depends(require_admin),
    _csrf: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Set a clinic as the active default fallback for inbound messages."""
    repo = ChatbotRepository(db, scope=auth.scope)
    _ensure_clinics_seeded(repo)
    try:
        updated = repo.set_default_clinic(slug)
    except FileNotFoundError as err:
        return _render_clinics_manager(request, repo, error_message=str(err), status_code=404)

    _get_orchestrator_with_config(updated.slug, clinic_record_to_config(updated))
    return _render_clinics_manager(
        request,
        repo,
        selected_slug=updated.slug,
        status_message=f"'{updated.name}' definida como clínica padrão.",
        trigger_refresh=True,
    )


@app.get("/admin/users", response_class=HTMLResponse)
def admin_list_users(
    request: Request,
    auth: AuthContext = Depends(require_admin),
    db: Session = Depends(get_request_db),
):
    """List panel users and creation form for agency administrators."""
    return _render_users_manager(request, db, auth)


@app.post("/admin/users", response_class=HTMLResponse)
def admin_create_user(
    request: Request,
    username: str = Form("", max_length=80),
    password: str = Form(""),
    role: str = Form("clinic_operator"),
    clinic_id: str = Form(""),
    auth: AuthContext = Depends(require_admin),
    _csrf: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Create a dashboard user account scoped to a clinic or agency administrator role."""
    cleaned_user = username.strip()
    if not cleaned_user:
        return _render_users_manager(
            request, db, auth, error_message="Informe o nome de usuário.", status_code=422
        )
    if len(password) < MIN_PASSWORD_LENGTH:
        return _render_users_manager(
            request,
            db,
            auth,
            error_message=f"A senha deve ter pelo menos {MIN_PASSWORD_LENGTH} caracteres.",
            status_code=422,
        )
    if role not in {"agency_admin", "clinic_operator"}:
        return _render_users_manager(request, db, auth, error_message="Papel de usuário inválido.", status_code=422)

    if db.query(UserModel).filter(UserModel.username == cleaned_user).first() is not None:
        return _render_users_manager(
            request, db, auth, error_message=f"O usuário '{cleaned_user}' já existe.", status_code=422
        )

    parsed_clinic_id: int | None = None
    if role == "clinic_operator":
        if not clinic_id.strip():
            return _render_users_manager(
                request,
                db,
                auth,
                error_message="Selecione uma clínica para contas de Operador.",
                status_code=422,
            )
        try:
            parsed_clinic_id = int(clinic_id.strip())
        except ValueError:
            return _render_users_manager(request, db, auth, error_message="Clínica selecionada inválida.", status_code=422)
        clinic_exists = db.query(ClinicModel).filter(ClinicModel.id == parsed_clinic_id).first()
        if clinic_exists is None:
            return _render_users_manager(request, db, auth, error_message="Clínica não encontrada.", status_code=422)

    user = UserModel(
        username=cleaned_user,
        password_hash=hash_password(password),
        role=role,
        clinic_id=parsed_clinic_id if role == "clinic_operator" else None,
        is_active=True,
        session_version=1,
    )
    db.add(user)
    db.commit()
    return _render_users_manager(
        request, db, auth, status_message=f"Usuário '{user.username}' criado com sucesso."
    )


@app.post("/admin/users/{user_id}/toggle-active", response_class=HTMLResponse)
def admin_toggle_user_active(
    request: Request,
    user_id: int,
    auth: AuthContext = Depends(require_admin),
    _csrf: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Enable or disable a dashboard user account and revoke sessions immediately when disabled."""
    if user_id == auth.user.id:
        return _render_users_manager(
            request, db, auth, error_message="Não é possível desativar o próprio usuário logado.", status_code=422
        )
    target = db.query(UserModel).filter(UserModel.id == user_id).first()
    if target is None:
        return _render_users_manager(request, db, auth, error_message="Usuário não encontrado.", status_code=404)

    target.is_active = not target.is_active
    db.commit()
    if not target.is_active:
        revoke_all_user_sessions(db, target)

    label = "ativado" if target.is_active else "desativado (sessões revogadas)"
    return _render_users_manager(request, db, auth, status_message=f"Usuário '{target.username}' {label}.")


@app.get("/dashboard/clinic-options", response_class=HTMLResponse)
def dashboard_clinic_options(
    request: Request,
    target: str = "filter",
    selected: str = "",
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_request_db),
):
    """Return <option> elements for global filter or simulator clinic selectors."""
    repo = ChatbotRepository(db, scope=auth.scope)
    clinics = repo.list_clinics()
    clinic_names = sorted({c.name for c in clinics} | set(repo.list_clinic_names()))
    return templates.TemplateResponse(
        request=request,
        name="partials/clinic_options.html",
        context={
            "target": target,
            "clinics": clinics,
            "clinic_names": clinic_names,
            "selected": selected,
        },
    )


@app.get("/dashboard/guide", response_class=HTMLResponse)
def dashboard_guide(
    request: Request,
    auth: AuthContext = Depends(require_admin),
    db: Session = Depends(get_request_db),
):
    """Render full interactive Knowledge Hub, live rules, roadmap timeline, and onboarding playbook."""
    repo = ChatbotRepository(db, scope=auth.scope)
    _ensure_clinics_seeded(repo)
    clinics = repo.list_clinics()
    total_clinics = len(clinics)
    active_clinics = sum(1 for c in clinics if c.is_active)

    docs = list_guide_documents()
    try:
        initial_doc = load_guide_document("state")
    except (KeyError, FileNotFoundError):
        initial_doc = None

    return templates.TemplateResponse(
        request=request,
        name="partials/guide_hub.html",
        context={
            "runtime": _build_runtime_health(),
            "total_clinics": total_clinics,
            "active_clinics": active_clinics,
            "docs": docs,
            "initial_doc": initial_doc,
            "rules": build_live_rules_snapshot(),
            "timeline": build_roadmap_timeline(),
            "playbook": build_onboarding_playbook(),
        },
    )


@app.get("/dashboard/guide/doc/{doc_key}", response_class=HTMLResponse)
def dashboard_guide_document(
    request: Request,
    doc_key: str,
    auth: AuthContext = Depends(require_admin),
):
    """Render a whitelisted project document safely in HTML for the admin knowledge hub."""
    try:
        doc = load_guide_document(doc_key)
    except (KeyError, FileNotFoundError, ValueError):
        return HTMLResponse(
            '<div role="alert" class="p-4 rounded-xl bg-rose-950 border border-rose-800 text-xs text-rose-200">'
            "Documento não encontrado ou fora da lista permitida."
            "</div>",
            status_code=404,
        )

    return templates.TemplateResponse(
        request=request,
        name="partials/guide_doc_viewer.html",
        context={"doc": doc},
    )


_APPOINTMENT_STATUS_LABELS: dict[str, str] = {
    "pending_confirmation": "Aguardando Confirmação",
    "confirmed": "Confirmado na Agenda",
    "confirmed_by_patient": "Presença Confirmada",
    "reschedule_requested": "Remarcação Solicitada",
    "cancelled_by_patient": "Cancelado pelo Paciente",
    "cancelled_by_clinic": "Cancelado pela Clínica",
    "rejected": "Recusado",
    "rescheduled": "Remarcado",
}


def _resolve_clinic_record_for_appointment(db: Session, appt) -> ClinicModel | None:
    """Lookup ClinicModel for an appointment record via clinic_id or clinic_name."""
    if appt.clinic_id is not None:
        rec = db.query(ClinicModel).filter(ClinicModel.id == appt.clinic_id).first()
        if rec is not None:
            return rec
    return db.query(ClinicModel).filter(ClinicModel.name == appt.clinic_name).first()


def _render_appointments_panel(
    request: Request,
    repo: ChatbotRepository,
    auth: AuthContext,
    *,
    clinic: str | None = None,
    mode: str = "real",
    status: str = "all",
    action_message: str | None = None,
    action_error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """Render HTMX Appointments & Reminders partial scoped to the active tenant and real/sandbox filter."""
    _ensure_clinics_seeded(repo)
    available_clinics = _list_clinic_choices(repo)
    clinic_name = _scoped_clinic_filter(auth, clinic, available_clinics)
    view_mode = mode if mode in {"real", "sandbox", "all"} else "real"
    only_sandbox = False if view_mode == "real" else (True if view_mode == "sandbox" else None)

    all_in_mode = repo.list_appointments(
        clinic_name=clinic_name,
        status="all",
        include_sandbox=(view_mode != "real"),
        only_sandbox=only_sandbox,
        limit=200,
    )
    filtered = [row for row in all_in_mode if status == "all" or row.status == status]

    pending_count = sum(1 for r in all_in_mode if r.status == "pending_confirmation")
    confirmed_count = sum(1 for r in all_in_mode if r.status in {"confirmed", "confirmed_by_patient"})
    patient_confirmed_count = sum(1 for r in all_in_mode if r.status == "confirmed_by_patient")
    reminders_sent_count = sum(
        1 for r in all_in_mode for rem in (r.reminders or []) if rem.status in {"sent", "delivered", "read"}
    )

    clinics_by_id = {c.id: c for c in repo.list_clinics()}
    clinics_by_name = {c.name: c for c in clinics_by_id.values()}

    formatted_items = []
    for row in filtered:
        c_rec = clinics_by_id.get(row.clinic_id) or clinics_by_name.get(row.clinic_name)
        tz_name = (getattr(c_rec, "timezone", None) or "America/Sao_Paulo") if c_rec else "America/Sao_Paulo"
        date_str, time_str, _ = format_appointment_datetime_pt(
            ensure_utc(row.starts_at) or row.starts_at,
            tz_name,
        )
        formatted_items.append(
            {
                "id": row.id,
                "clinic_name": row.clinic_name,
                "patient_name": row.patient_name,
                "patient_phone": row.patient_phone,
                "service_name": row.service_name,
                "duration_minutes": row.duration_minutes,
                "date_str": date_str,
                "time_str": time_str,
                "status": row.status,
                "status_label": _APPOINTMENT_STATUS_LABELS.get(row.status, row.status),
                "source": row.source,
                "is_sandbox": row.is_sandbox,
                "calendar_provider": row.calendar_provider,
                "rescheduled_from_id": row.rescheduled_from_id,
                "reminders": row.reminders,
            }
        )

    tomorrow_local = (datetime.now(ZoneInfo("America/Sao_Paulo")) + timedelta(days=1)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    default_test_slug = (
        auth.scope.clinic_slug
        if not auth.is_agency_admin and auth.scope.clinic_slug
        else (available_clinics[0]["slug"] if available_clinics else settings.active_client)
    )

    return templates.TemplateResponse(
        request=request,
        name="partials/appointments_panel.html",
        context={
            "appointments": formatted_items,
            "pending_count": pending_count,
            "confirmed_count": confirmed_count,
            "patient_confirmed_count": patient_confirmed_count,
            "reminders_sent_count": reminders_sent_count,
            "view_mode": view_mode,
            "status_filter": status,
            "available_clinics": available_clinics,
            "default_test_slug": default_test_slug,
            "default_test_datetime": tomorrow_local.strftime("%Y-%m-%dT%H:%M"),
            "action_message": action_message,
            "action_error": action_error,
        },
        status_code=status_code,
    )


@app.get("/dashboard/appointments", response_class=HTMLResponse)
def dashboard_appointments_partial(
    request: Request,
    clinic: str | None = None,
    mode: str = "real",
    status: str = "all",
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_request_db),
):
    """Return HTMX partial listing clinic pre-bookings, confirmed appointments, and reminders."""
    repo = ChatbotRepository(db, scope=auth.scope)
    return _render_appointments_panel(request, repo, auth, clinic=clinic, mode=mode, status=status)


@app.post("/dashboard/appointments/{appointment_id}/confirm", response_class=HTMLResponse)
async def dashboard_confirm_appointment(
    request: Request,
    appointment_id: int,
    clinic: str | None = Form(default=None),
    mode: str = Form(default="real"),
    status: str = Form(default="all"),
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Confirm a pre-booking, write calendar event, schedule reminders, and notify the patient on WhatsApp."""
    repo = ChatbotRepository(db, scope=auth.scope)
    appt = repo.get_appointment(appointment_id)
    if appt is None:
        return _render_appointments_panel(
            request,
            repo,
            auth,
            clinic=clinic,
            mode=mode,
            status=status,
            action_error="Agendamento não encontrado ou fora do seu acesso.",
            status_code=404,
        )

    clinic_rec = _resolve_clinic_record_for_appointment(db, appt)
    clinic_cfg = clinic_record_to_config(clinic_rec) if clinic_rec else web_orchestrator.clinic_config
    phone_number_id = clinic_rec.meta_phone_number_id if clinic_rec else None
    gateway = _resolve_gateway_for_phone_number_id(phone_number_id)

    try:
        res = await SchedulingService(web_orchestrator.lead_service.notification_service).confirm_appointment(
            db=db,
            repo=repo,
            appointment_id=appointment_id,
            clinic_config=clinic_cfg,
            gateway=gateway,
            confirmed_by_user_id=auth.user.id,
            meta_phone_number_id=phone_number_id,
            send_confirmation=True,
        )
    except FileNotFoundError as err:
        return _render_appointments_panel(
            request, repo, auth, clinic=clinic, mode=mode, status=status, action_error=str(err), status_code=404
        )
    except (ValueError, CalendarProviderError) as err:
        return _render_appointments_panel(
            request, repo, auth, clinic=clinic, mode=mode, status=status, action_error=str(err), status_code=422
        )

    if res.whatsapp_mode == "sandbox_simulated":
        msg = f"Agendamento #{res.appointment.id} confirmado na Agenda de Testes (nenhum WhatsApp real disparado)."
    elif res.whatsapp_sent:
        msg = f"Agendamento #{res.appointment.id} confirmado na agenda e WhatsApp enviado ao paciente ({res.whatsapp_mode})."
    else:
        msg = (
            f"Agendamento #{res.appointment.id} confirmado na agenda, mas o aviso WhatsApp falhou: "
            f"{res.whatsapp_error or 'verifique Operação ao Vivo'}."
        )
    return _render_appointments_panel(
        request, repo, auth, clinic=clinic, mode=mode, status=status, action_message=msg
    )


@app.post("/dashboard/appointments/{appointment_id}/reject", response_class=HTMLResponse)
async def dashboard_reject_appointment(
    request: Request,
    appointment_id: int,
    clinic: str | None = Form(default=None),
    mode: str = Form(default="real"),
    status: str = Form(default="all"),
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Reject a pending pre-booking without creating a calendar event."""
    repo = ChatbotRepository(db, scope=auth.scope)
    appt = repo.get_appointment(appointment_id)
    if appt is None:
        return _render_appointments_panel(
            request, repo, auth, clinic=clinic, mode=mode, status=status, action_error="Agendamento não encontrado.", status_code=404
        )
    clinic_rec = _resolve_clinic_record_for_appointment(db, appt)
    clinic_cfg = clinic_record_to_config(clinic_rec) if clinic_rec else web_orchestrator.clinic_config
    await SchedulingService(web_orchestrator.lead_service.notification_service).cancel_or_reject_appointment(
        db=db,
        repo=repo,
        appointment_id=appointment_id,
        clinic_config=clinic_cfg,
        new_status="rejected",
        notify_patient=False,
    )
    return _render_appointments_panel(
        request,
        repo,
        auth,
        clinic=clinic,
        mode=mode,
        status=status,
        action_message=f"Pré-agendamento #{appointment_id} recusado.",
    )


@app.post("/dashboard/appointments/{appointment_id}/cancel", response_class=HTMLResponse)
async def dashboard_cancel_appointment(
    request: Request,
    appointment_id: int,
    clinic: str | None = Form(default=None),
    mode: str = Form(default="real"),
    status: str = Form(default="all"),
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Cancel a confirmed appointment from the dashboard and skip pending reminders."""
    repo = ChatbotRepository(db, scope=auth.scope)
    appt = repo.get_appointment(appointment_id)
    if appt is None:
        return _render_appointments_panel(
            request, repo, auth, clinic=clinic, mode=mode, status=status, action_error="Agendamento não encontrado.", status_code=404
        )
    clinic_rec = _resolve_clinic_record_for_appointment(db, appt)
    clinic_cfg = clinic_record_to_config(clinic_rec) if clinic_rec else web_orchestrator.clinic_config
    phone_number_id = clinic_rec.meta_phone_number_id if clinic_rec else None
    gateway = _resolve_gateway_for_phone_number_id(phone_number_id)
    await SchedulingService(web_orchestrator.lead_service.notification_service).cancel_or_reject_appointment(
        db=db,
        repo=repo,
        appointment_id=appointment_id,
        clinic_config=clinic_cfg,
        new_status="cancelled_by_clinic",
        gateway=gateway,
        meta_phone_number_id=phone_number_id,
        notify_patient=not appt.is_sandbox,
    )
    return _render_appointments_panel(
        request,
        repo,
        auth,
        clinic=clinic,
        mode=mode,
        status=status,
        action_message=f"Agendamento #{appointment_id} cancelado e lembretes pendentes suspensos.",
    )


@app.post("/dashboard/appointments/sync", response_class=HTMLResponse)
async def dashboard_sync_appointments(
    request: Request,
    clinic: str | None = Form(default=None),
    mode: str = Form(default="real"),
    status: str = Form(default="all"),
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Manually trigger calendar sync and due reminder dispatch from the dashboard."""
    repo = ChatbotRepository(db, scope=auth.scope)
    service = ReminderService(web_orchestrator.lead_service.notification_service)
    if auth.is_agency_admin:
        summary = await service.run_due_reminders(db=db, gateway_resolver=_resolve_gateway_for_phone_number_id)
    else:
        clinic_rec = db.query(ClinicModel).filter(ClinicModel.id == auth.scope.clinic_id).first()
        sync_res = (
            service.sync_clinic_calendar_events(db=db, clinic_record=clinic_rec)
            if clinic_rec is not None
            else {"imported": 0, "updated": 0, "skipped_no_phone": 0, "errors": 0}
        )
        summary = {
            "synced_imported": sync_res["imported"],
            "synced_updated": sync_res["updated"],
            "sent": 0,
        }
    msg = (
        f"Sincronização concluída: {summary.get('synced_imported', 0)} evento(s) importado(s), "
        f"{summary.get('synced_updated', 0)} atualizado(s) e {summary.get('sent', 0)} lembrete(s) enviado(s)."
    )
    return _render_appointments_panel(request, repo, auth, clinic=clinic, mode=mode, status=status, action_message=msg)


@app.post("/dashboard/appointments/test-block", response_class=HTMLResponse)
def dashboard_create_test_calendar_block(
    request: Request,
    clinic_slug: str = Form(""),
    starts_at_local: str = Form(...),
    duration_minutes: int = Form(60),
    service_name: str = Form("Bloqueio de Teste (Simulado)"),
    clinic: str | None = Form(default=None),
    mode: str = Form(default="sandbox"),
    status: str = Form(default="all"),
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Create a simulated busy interval in the isolated Test Calendar for /chat testing."""
    repo = ChatbotRepository(db, scope=auth.scope)
    _ensure_clinics_seeded(repo)
    target_slug = (clinic_slug or "").strip() or (
        auth.scope.clinic_slug if not auth.is_agency_admin else settings.active_client
    )
    if not auth.is_agency_admin and target_slug != auth.scope.clinic_slug:
        raise HTTPException(status_code=403, detail="Operador só pode gerenciar a agenda de testes da própria clínica.")
    clinic_rec = repo.get_clinic_by_slug(target_slug)
    if clinic_rec is None:
        return _render_appointments_panel(
            request, repo, auth, clinic=clinic, mode=mode, status=status, action_error="Clínica não encontrada.", status_code=404
        )

    tz = ZoneInfo(clinic_rec.timezone or "America/Sao_Paulo")
    try:
        parsed_local = datetime.fromisoformat(starts_at_local.strip())
    except ValueError:
        return _render_appointments_panel(
            request,
            repo,
            auth,
            clinic=clinic,
            mode="sandbox",
            status=status,
            action_error="Data/hora inválida para bloqueio de teste.",
            status_code=422,
        )
    if parsed_local.tzinfo is None:
        parsed_local = parsed_local.replace(tzinfo=tz)
    starts_utc = parsed_local.astimezone(timezone.utc)
    dur = max(10, min(480, int(duration_minutes or 60)))
    ends_utc = starts_utc + timedelta(minutes=dur)

    repo.create_appointment(
        clinic_id=clinic_rec.id,
        clinic_name=clinic_rec.name,
        patient_name="Bloqueio Teste",
        patient_phone="0000000000",
        service_name=(service_name or "Bloqueio de Teste").strip()[:180],
        duration_minutes=dur,
        starts_at=starts_utc,
        ends_at=ends_utc,
        status="confirmed",
        source="simulator_test",
        is_sandbox=True,
        calendar_provider="test_calendar",
    )
    return _render_appointments_panel(
        request,
        repo,
        auth,
        clinic=clinic,
        mode="sandbox",
        status=status,
        action_message="Bloqueio adicionado na Agenda de Testes! O Simulador /chat evitará esse horário.",
    )


@app.post("/dashboard/appointments/test-clear", response_class=HTMLResponse)
def dashboard_clear_test_calendar(
    request: Request,
    clinic: str | None = Form(default=None),
    mode: str = Form(default="sandbox"),
    status: str = Form(default="all"),
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Clear isolated Test Calendar appointments within active tenant scope."""
    repo = ChatbotRepository(db, scope=auth.scope)
    target_clinic_id = None
    if not auth.is_agency_admin:
        target_clinic_id = auth.scope.clinic_id
    elif clinic:
        available = _list_clinic_choices(repo)
        resolved_name = _resolve_clinic_filter(clinic, available)
        rec = db.query(ClinicModel).filter(ClinicModel.name == resolved_name).first() if resolved_name else None
        target_clinic_id = rec.id if rec else None
    deleted = repo.clear_sandbox_appointments(clinic_id=target_clinic_id)
    return _render_appointments_panel(
        request,
        repo,
        auth,
        clinic=clinic,
        mode="sandbox",
        status=status,
        action_message=f"Agenda de Testes limpa ({deleted} registro(s) removido(s)).",
    )


@app.post("/admin/reminders/run")
async def run_reminders_endpoint(
    request: Request,
    x_admin_token: str | None = Header(None, alias="X-Admin-Token"),
    auth: AuthContext | None = Depends(get_optional_auth),
    db: Session = Depends(get_request_db),
):
    """Trigger calendar event sync and due 24h/2h reminder dispatches (for external cron or agency admin)."""
    if x_admin_token is not None:
        expected_token = (settings.admin_debug_token or "").strip()
        if not expected_token:
            raise HTTPException(status_code=503, detail="Admin debug token is not configured.")
        if not hmac.compare_digest(x_admin_token.strip(), expected_token):
            raise HTTPException(status_code=401, detail="Unauthorized admin token.")
    elif auth is not None:
        if not auth.is_agency_admin:
            raise HTTPException(status_code=403, detail="Acesso restrito a administradores da agência.")
        await require_csrf(request, auth)
    else:
        raise HTTPException(status_code=401, detail="Authentication required.")

    summary = await ReminderService(web_orchestrator.lead_service.notification_service).run_due_reminders(
        db=db,
        gateway_resolver=_resolve_gateway_for_phone_number_id,
    )
    return {"status": "ok", **summary}


@app.post("/chat", response_class=HTMLResponse)
async def chat_message(
    request: Request,
    message: str = Form(..., max_length=2000),
    session_id: str = Form("web_user"),
    from_me: bool = Form(default=False),
    send_real_notifications: bool = Form(default=False),
    clinic_slug: str = Form(default=""),
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Process a simulator chat message via HTMX with user-scoped sandbox session isolation."""
    cleaned = message.strip()
    if not cleaned:
        return HTMLResponse("")

    requested_slug = clinic_slug.strip()
    if not auth.is_agency_admin:
        if not auth.scope.clinic_slug:
            raise HTTPException(status_code=403, detail="Operador sem clínica vinculada.")
        if requested_slug and requested_slug != auth.scope.clinic_slug:
            raise HTTPException(status_code=403, detail="Operador só pode simular sua própria clínica.")
        target_slug = auth.scope.clinic_slug
    else:
        target_slug = requested_slug or settings.active_client

    try:
        orchestrator, clinic_cfg = _get_orchestrator_and_config_for_slug(target_slug, db=db)
    except (ValueError, FileNotFoundError) as err:
        raise HTTPException(status_code=404, detail=str(err))

    clinic_record = ChatbotRepository(db).get_clinic_by_slug(target_slug)
    safe_suffix = re.sub(r"[^A-Za-z0-9_-]", "", session_id)[:32] or "default"
    sandbox_session_id = f"web_{target_slug[:50]}:u{auth.user.id}:{safe_suffix}"

    pending_notifications: list[PendingNotification] = []
    booking_events: list[dict] = []
    response = await run_in_threadpool(
        orchestrator.process_message,
        user_text=cleaned,
        session_id=sandbox_session_id,
        user_phone="5511999998888",
        from_me=from_me,
        db=db,
        clinic_config=clinic_cfg,
        clinic_id=clinic_record.id if clinic_record else None,
        pending_notifications=pending_notifications,
        booking_events=booking_events,
    )

    notification_feedback: dict | None = None
    if pending_notifications:
        if not clinic_cfg.clinic.allow_simulator_notifications:
            if send_real_notifications:
                notification_feedback = {
                    "kind": "blocked",
                    "message": (
                        "Alerta real bloqueado: habilite 'Permitir disparos reais via Simulador' "
                        "no cadastro desta clínica."
                    ),
                }
            else:
                notification_feedback = {
                    "kind": "suppressed",
                    "message": "Modo Sandbox: alerta à recepção registrado apenas em log (envio real desligado).",
                }
        elif send_real_notifications:
            summary = await _dispatch_clinic_notifications(
                pending_notifications,
                phone_number_id=clinic_record.meta_phone_number_id if clinic_record else None,
                trigger_source="simulator",
                db=db,
                notification_service=orchestrator.lead_service.notification_service,
            )
            if summary.skipped_disabled and not summary.attempted:
                notification_feedback = {
                    "kind": "suppressed",
                    "message": "Notificação desse tipo está desativada nas configurações desta clínica.",
                }
            elif summary.sent > 0 and summary.failed == 0:
                tpl_note = (
                    f" ({summary.template_fallbacks} via Template Meta por janela 24h)"
                    if summary.template_fallbacks
                    else ""
                )
                notification_feedback = {
                    "kind": "sent",
                    "message": f"Alerta real enviado para {summary.sent} número(s) da recepção{tpl_note}.",
                }
            elif summary.sent > 0 and summary.failed > 0:
                notification_feedback = {
                    "kind": "partial",
                    "message": (
                        f"Alerta enviado para {summary.sent} número(s), mas {summary.failed} falhou "
                        "(verifique Operação ao Vivo)."
                    ),
                }
            else:
                notification_feedback = {
                    "kind": "failed",
                    "message": "Falha ao enviar alerta real à recepção (verifique Operação ao Vivo / Meta).",
                }
        else:
            notification_feedback = {
                "kind": "suppressed",
                "message": (
                    "Modo Sandbox: marque 'Disparar alerta real à recepção neste teste' para enviar no WhatsApp."
                ),
            }

    if from_me and response.handoff_reason == "human_intervention_from_me":
        mode = "staff_from_me"
    elif from_me and is_reactivation_command(cleaned):
        mode = "reactivated"
    else:
        mode = "patient_turn"

    tpl_resp = templates.TemplateResponse(
        request=request,
        name="partials/chat_messages.html",
        context={
            "mode": mode,
            "cleaned": cleaned,
            "response": response,
            "notification_feedback": notification_feedback,
            "booking_events": booking_events,
        },
    )
    if booking_events:
        tpl_resp.headers["HX-Trigger"] = "refreshAppointments"
    return tpl_resp


@app.post("/chat/reset", response_class=HTMLResponse)
def reset_chat(
    request: Request,
    session_id: str = Form("web_user"),
    clinic_slug: str = Form(default=""),
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Reset the authenticated user's isolated web simulator conversation session."""
    requested_slug = clinic_slug.strip()
    if not auth.is_agency_admin:
        if not auth.scope.clinic_slug:
            raise HTTPException(status_code=403, detail="Operador sem clínica vinculada.")
        if requested_slug and requested_slug != auth.scope.clinic_slug:
            raise HTTPException(status_code=403, detail="Operador só pode simular sua própria clínica.")
        target_slug = auth.scope.clinic_slug
    else:
        target_slug = requested_slug or settings.active_client

    try:
        orchestrator = _get_orchestrator_for_slug(target_slug, db=db)
    except (ValueError, FileNotFoundError):
        orchestrator = web_orchestrator

    safe_suffix = re.sub(r"[^A-Za-z0-9_-]", "", session_id)[:32] or "default"
    sandbox_session_id = f"web_{target_slug[:50]}:u{auth.user.id}:{safe_suffix}"
    orchestrator.reset_session(sandbox_session_id, db=db)
    return templates.TemplateResponse(
        request=request,
        name="partials/chat_reset.html",
        context={},
    )


@app.get("/leads", response_class=HTMLResponse)
def list_leads_partial(
    request: Request,
    clinic: str | None = None,
    include_sandbox: bool = True,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_request_db),
):
    """Return an HTMX partial HTML table of captured leads with tenant and sandbox filtering."""
    repo = ChatbotRepository(db, scope=auth.scope)
    available_clinics = _list_clinic_choices(repo)
    clinic_name = _scoped_clinic_filter(auth, clinic, available_clinics)
    leads = repo.list_leads(
        clinic_name=clinic_name,
        exclude_sandbox=not include_sandbox,
    )
    lead_notif_map = repo.get_latest_lead_notification_status_map([lead.id for lead in leads])
    return templates.TemplateResponse(
        request=request,
        name="partials/leads_table.html",
        context={"leads": leads, "lead_notif_map": lead_notif_map},
    )


@app.get("/leads/export.csv")
def export_leads_csv(
    clinic: str | None = None,
    include_sandbox: bool = True,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_request_db),
):
    """Download leads within tenant scope as UTF-8 BOM CSV spreadsheet."""
    repo = ChatbotRepository(db, scope=auth.scope)
    available_clinics = _list_clinic_choices(repo)
    clinic_name = _scoped_clinic_filter(auth, clinic, available_clinics)
    leads = repo.list_leads(
        clinic_name=clinic_name,
        exclude_sandbox=not include_sandbox,
    )
    csv_text = export_leads_to_csv(leads)
    return Response(
        content=csv_text.encode("utf-8-sig"),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="leads_clinica.csv"'},
    )


@app.get("/metrics")
@app.get("/api/metrics")
def get_metrics(
    clinic: str | None = None,
    include_sandbox: bool = True,
    auth: AuthContext = Depends(require_user),
    db: Session = Depends(get_request_db),
):
    """Return consolidated metrics scoped to the authenticated agency admin or clinic operator."""
    repo = ChatbotRepository(db, scope=auth.scope)
    available_clinics = _list_clinic_choices(repo)
    clinic_name = _scoped_clinic_filter(auth, clinic, available_clinics)
    return repo.get_agency_metrics(
        clinic_name=clinic_name,
        exclude_sandbox=not include_sandbox,
    )


@app.post("/admin/init-evolution-schema")
def init_evolution_schema(
    auth: AuthContext = Depends(require_admin),
    _csrf: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_request_db),
):
    """Create dedicated 'evolution' schema in PostgreSQL for Evolution API (agency_admin only)."""
    try:
        from sqlalchemy import text
        bind = db.get_bind()
        if bind.dialect.name == "postgresql":
            db.execute(text("CREATE SCHEMA IF NOT EXISTS evolution;"))
            db.commit()
            return {"status": "success", "message": "Schema 'evolution' criado com sucesso no PostgreSQL!"}
        return {"status": "success", "message": "Ambiente local (SQLite) não requer schemas separados."}
    except Exception:
        logger.exception("Erro ao criar schema evolution")
        return JSONResponse(
            {"status": "error", "detail": "Erro interno ao inicializar schema. Consulte os logs do servidor."},
            status_code=500,
        )


@app.post("/admin/lgpd-cleanup")
async def lgpd_cleanup(
    request: Request,
    days: int | None = Query(default=None, ge=1, le=3650),
    x_admin_token: str | None = Header(None, alias="X-Admin-Token"),
    auth: AuthContext | None = Depends(get_optional_auth),
    db: Session = Depends(get_request_db),
):
    """Purge patient conversations, messages, and leads older than configured LGPD retention window."""
    if x_admin_token is not None:
        expected_token = (settings.admin_debug_token or "").strip()
        if not expected_token:
            raise HTTPException(status_code=503, detail="Admin debug token is not configured.")
        if not hmac.compare_digest(x_admin_token.strip(), expected_token):
            raise HTTPException(status_code=401, detail="Unauthorized admin token.")
    elif auth is not None:
        if not auth.is_agency_admin:
            raise HTTPException(status_code=403, detail="Acesso restrito a administradores da agência.")
        await require_csrf(request, auth)
    else:
        raise HTTPException(status_code=401, detail="Authentication required.")

    retention_days = days if days is not None else settings.lgpd_retention_days
    deleted_count = ChatbotRepository(db).delete_data_older_than(retention_days)
    return {
        "status": "ok",
        "retention_days": retention_days,
        "deleted_conversations": deleted_count,
    }



def _resolve_clinic_session_id(repo: ChatbotRepository, clinic: ClinicModel, sender_phone: str) -> str:
    """Resolve always-prefixed WhatsApp session_id with strict clinic ownership check on legacy bridge."""
    prefixed = f"{clinic.slug}:{sender_phone}"
    if clinic.is_default and repo.get_conversation_by_session(prefixed) is None:
        legacy = repo.get_conversation_by_session(sender_phone)
        if legacy is not None and (
            legacy.clinic_id == clinic.id
            or (legacy.clinic_id is None and legacy.clinic_name == clinic.name)
        ):
            return sender_phone
    return prefixed


def _resolve_inbound_target_with_config(
    parsed: ParsedWebhookMessage,
) -> tuple[ConversationOrchestrator, str, str | None, str, ClinicConfig, int | None] | None:
    """Resolve target orchestrator, isolated session_id, Meta phone_number_id, slug, ClinicConfig, and clinic_id."""
    inbound_phone_id = (parsed.instance or "").strip() or None
    if web_orchestrator.session_factory is not SessionLocal:
        return (
            web_orchestrator,
            parsed.sender_phone,
            inbound_phone_id,
            settings.active_client,
            web_orchestrator.clinic_config,
            None,
        )

    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        _ensure_clinics_seeded(repo)
        matched = repo.get_clinic_by_phone_number_id(inbound_phone_id, include_inactive=True) if inbound_phone_id else None
        if matched is not None:
            if not matched.is_active:
                logger.warning(
                    "Ignorando webhook Meta para clínica inativa '%s' (sender=%s).",
                    matched.slug,
                    mask_phone(parsed.sender_phone),
                )
                return None
            cfg = clinic_record_to_config(matched)
            orch = _get_orchestrator_with_config(matched.slug, cfg)
            session_id = _resolve_clinic_session_id(repo, matched, parsed.sender_phone)
            return orch, session_id, matched.meta_phone_number_id or inbound_phone_id, matched.slug, cfg, matched.id

        default_clinic = repo.get_default_clinic()
        if default_clinic is not None:
            cfg = clinic_record_to_config(default_clinic)
            orch = _get_orchestrator_with_config(default_clinic.slug, cfg)
            session_id = _resolve_clinic_session_id(repo, default_clinic, parsed.sender_phone)
            return (
                orch,
                session_id,
                inbound_phone_id or default_clinic.meta_phone_number_id,
                default_clinic.slug,
                cfg,
                default_clinic.id,
            )
    finally:
        db.close()

    return (
        web_orchestrator,
        parsed.sender_phone,
        inbound_phone_id,
        settings.active_client,
        web_orchestrator.clinic_config,
        None,
    )


def _resolve_inbound_target(parsed: ParsedWebhookMessage) -> tuple[ConversationOrchestrator, str, str | None, str]:
    """Resolve target orchestrator, isolated session_id, Meta phone_number_id, and clinic_slug."""
    resolved = _resolve_inbound_target_with_config(parsed)
    if resolved is None:
        return web_orchestrator, parsed.sender_phone, parsed.instance, settings.active_client
    orch, session_id, phone_id, slug, _, _ = resolved
    return orch, session_id, phone_id, slug


def _inspect_audio_preconditions(
    orchestrator: ConversationOrchestrator,
    session_id: str,
    external_message_id: str | None,
) -> tuple[bool, bool]:
    """Return (skip_download, is_duplicate) before downloading external audio bytes."""
    db = orchestrator.session_factory()
    try:
        repo = ChatbotRepository(db)
        if external_message_id and repo.has_message_with_external_id(external_message_id):
            return True, True
        conv = db.query(ConversationModel).filter(ConversationModel.session_id == session_id).first()
        if conv is not None and conv.status in {"human", "opted_out"}:
            return True, False
        return False, False
    finally:
        db.close()


def _resolve_gateway_for_phone_number_id(phone_number_id: str | None = None) -> WhatsAppGateway:
    """Resolve active WhatsAppGateway, binding a clinic-specific Meta phone_number_id when present."""
    gateway = whatsapp_gateway
    if (
        isinstance(whatsapp_gateway, MetaCloudGateway)
        and phone_number_id
        and phone_number_id.strip()
        and phone_number_id.strip() != whatsapp_gateway.phone_number_id
    ):
        return MetaCloudGateway(
            access_token=whatsapp_gateway.access_token,
            phone_number_id=phone_number_id.strip(),
            api_version=whatsapp_gateway.api_version,
            timeout=whatsapp_gateway.timeout,
            max_retries=whatsapp_gateway.max_retries,
            transport=whatsapp_gateway.transport,
        )
    return gateway


async def _dispatch_clinic_notifications(
    notifications: list[PendingNotification],
    *,
    phone_number_id: str | None = None,
    trigger_source: str = "whatsapp",
    db: Session | None = None,
    session_factory=None,
    notification_service: NotificationService | None = None,
) -> NotificationDispatchSummary:
    """Fail-safe async dispatcher for active reception alerts with DB audit logging."""
    if not notifications:
        return NotificationDispatchSummary()

    service = notification_service or web_orchestrator.lead_service.notification_service
    gateway = _resolve_gateway_for_phone_number_id(phone_number_id)
    close_db = db is None
    active_db = db if db is not None else (session_factory or SessionLocal)()
    try:
        return await service.dispatch_pending_notifications(
            notifications,
            gateway=gateway,
            db=active_db,
            meta_phone_number_id=phone_number_id,
            trigger_source=trigger_source,
            event_recorder=_record_meta_event,
        )
    except Exception as err:
        logger.exception("Falha fail-safe ao despachar notificações à recepção: %s", err)
        return NotificationDispatchSummary(failed=len(notifications))
    finally:
        if close_db:
            active_db.close()


async def _handle_meta_notification_statuses(statuses: list[dict]) -> None:
    """Process Meta statuses[] callbacks for persisted notification logs and async 131047 retries."""
    if not statuses:
        return
    db = web_orchestrator.session_factory()
    try:
        await web_orchestrator.lead_service.notification_service.process_meta_status_callbacks(
            statuses,
            db=db,
            gateway_resolver=_resolve_gateway_for_phone_number_id,
            event_recorder=_record_meta_event,
        )
    except Exception as err:
        logger.exception("Erro ao processar callbacks statuses[] para notificações: %s", err)
    finally:
        db.close()


async def _send_whatsapp_reply(phone: str, reply: str, phone_number_id: str | None = None) -> None:
    """Send a reply via the active WhatsApp gateway (supporting per-clinic Meta phone_number_id)."""
    gateway = _resolve_gateway_for_phone_number_id(phone_number_id)

    result = await gateway.send_text_message(to_phone=phone, text=reply)
    _record_meta_event(
        "outbound_result",
        gateway=type(gateway).__name__,
        phone_number_id=phone_number_id,
        to_phone=mask_phone(phone),
        success=result.success,
        message_id=result.message_id,
        error=result.error,
        reply_length=len(reply),
    )
    if not result.success:
        logger.error("Falha ao enviar resposta WhatsApp para %s: %s", mask_phone(phone), result.error)
    else:
        logger.info(
            "Resposta WhatsApp enviada para %s (gateway=%s, id=%s).",
            mask_phone(phone),
            type(gateway).__name__,
            result.message_id,
        )


async def _process_parsed_whatsapp_message(parsed: ParsedWebhookMessage) -> dict:
    """Shared inbound WhatsApp handler for Evolution API and Meta Cloud API."""
    if not parsed.is_valid or not parsed.sender_phone:
        return {"status": "ignored", "reason": "unsupported_or_invalid_event"}

    resolved = _resolve_inbound_target_with_config(parsed)
    if resolved is None:
        return {"status": "ignored", "reason": "clinic_inactive"}
    orchestrator, session_id, target_phone_number_id, clinic_slug, active_config, clinic_id = resolved

    # 1. Staff intervention or reactivation from clinic WhatsApp phone (fromMe = True)
    if parsed.from_me:
        from_me_resp = await run_in_threadpool(
            orchestrator.process_message,
            user_text=parsed.text or "",
            session_id=session_id,
            user_phone=parsed.sender_phone,
            external_message_id=parsed.message_id,
            from_me=True,
            clinic_config=active_config,
            clinic_id=clinic_id,
        )
        if not from_me_resp.handoff and is_reactivation_command(parsed.text or ""):
            return {"status": "bot_reactivated", "paused": False, "clinic": clinic_slug}
        return {"status": "staff_intervention_recorded", "paused": True, "clinic": clinic_slug}

    # 2. Audio message handling (pre-check idempotency and paused state before downloading audio)
    media_lookup_id = parsed.media_id or parsed.message_id
    if parsed.is_audio and media_lookup_id:
        skip_download, is_duplicate = await run_in_threadpool(
            _inspect_audio_preconditions,
            orchestrator,
            session_id,
            parsed.message_id,
        )
        if is_duplicate:
            return {"status": "audio_processed", "reply_sent": False, "clinic": clinic_slug}

        audio_bytes = b""
        if not skip_download:
            try:
                audio_bytes = await whatsapp_gateway.fetch_media_bytes(media_lookup_id)
            except Exception as e:
                logger.warning("Falha ao baixar áudio do WhatsApp: %s", e)

        pending_notifications: list[PendingNotification] = []
        bot_response = await run_in_threadpool(
            orchestrator.process_audio_message,
            audio_bytes=audio_bytes,
            mime_type=parsed.audio_mimetype or "audio/ogg",
            session_id=session_id,
            user_phone=parsed.sender_phone,
            external_message_id=parsed.message_id,
            clinic_config=active_config,
            clinic_id=clinic_id,
            pending_notifications=pending_notifications,
        )
        if bot_response.reply:
            await _send_whatsapp_reply(parsed.sender_phone, bot_response.reply, phone_number_id=target_phone_number_id)
        else:
            _record_meta_event("reply_skipped", to_phone=mask_phone(parsed.sender_phone), reason="empty_reply_audio")
        if pending_notifications:
            await _dispatch_clinic_notifications(
                pending_notifications,
                phone_number_id=target_phone_number_id,
                trigger_source="whatsapp",
                session_factory=orchestrator.session_factory,
                notification_service=orchestrator.lead_service.notification_service,
            )
        return {"status": "audio_processed", "reply_sent": bool(bot_response.reply), "clinic": clinic_slug}

    # 3. Text message handling with debouncing (isolated per clinic + phone)
    async def flush_debounced(phone: str, text: str, last_id: str | None):
        pending_notifications: list[PendingNotification] = []
        bot_response = await run_in_threadpool(
            orchestrator.process_message,
            user_text=text,
            session_id=session_id,
            user_phone=phone,
            external_message_id=last_id,
            clinic_config=active_config,
            clinic_id=clinic_id,
            pending_notifications=pending_notifications,
        )
        if bot_response.reply:
            await _send_whatsapp_reply(phone, bot_response.reply, phone_number_id=target_phone_number_id)
        else:
            _record_meta_event("reply_skipped", to_phone=mask_phone(phone), reason="empty_reply_or_duplicate")
        if pending_notifications:
            await _dispatch_clinic_notifications(
                pending_notifications,
                phone_number_id=target_phone_number_id,
                trigger_source="whatsapp",
                session_factory=orchestrator.session_factory,
                notification_service=orchestrator.lead_service.notification_service,
            )

    if parsed.text:
        await debouncer.add_message(
            sender_phone=parsed.sender_phone,
            text=parsed.text,
            external_message_id=parsed.message_id,
            on_flush=flush_debounced,
            buffer_key=f"{clinic_slug}:{parsed.sender_phone}",
        )

    return {"status": "received", "queued": True, "clinic": clinic_slug}


@app.post("/webhook/evolution")
async def evolution_webhook(
    request: Request,
    apikey: str | None = Header(None),
    x_webhook_secret: str | None = Header(None),
):
    """Secure webhook endpoint for receiving WhatsApp messages from Evolution API v2."""
    meta_mode_active = settings.whatsapp_provider == "meta" or (
        settings.whatsapp_provider == "auto" and isinstance(whatsapp_gateway, MetaCloudGateway)
    )
    if meta_mode_active:
        raise HTTPException(status_code=404, detail="Evolution webhook disabled in Meta mode.")

    expected_secret = (settings.webhook_secret or "").strip()
    if not expected_secret:
        logger.error("WEBHOOK_SECRET não configurado; bloqueando /webhook/evolution.")
        raise HTTPException(status_code=503, detail="Webhook secret is not configured.")

    provided_secret = (x_webhook_secret or apikey or "").strip()
    if not provided_secret or not hmac.compare_digest(provided_secret, expected_secret):
        raise HTTPException(status_code=401, detail="Unauthorized webhook secret.")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    parsed = parse_evolution_webhook(payload)
    return await _process_parsed_whatsapp_message(parsed)


@app.get("/webhook/meta")
def meta_webhook_verify(
    hub_mode: str | None = Query(None, alias="hub.mode"),
    hub_verify_token: str | None = Query(None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(None, alias="hub.challenge"),
):
    """Meta WhatsApp Cloud API webhook verification handshake (hub.challenge)."""
    expected_token = (settings.meta_verify_token or "").strip()
    if (
        hub_mode == "subscribe"
        and hub_challenge is not None
        and expected_token
        and hub_verify_token is not None
        and hmac.compare_digest(hub_verify_token, expected_token)
    ):
        logger.info("Webhook oficial da Meta verificado com sucesso!")
        return PlainTextResponse(content=hub_challenge, status_code=200)

    logger.warning("Falha na verificação do webhook da Meta (mode=%s).", hub_mode)
    raise HTTPException(status_code=403, detail="Invalid Meta webhook verification token.")


@app.post("/webhook/meta")
async def meta_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(None, alias="X-Hub-Signature-256"),
):
    """Official Meta WhatsApp Business Cloud API webhook endpoint."""
    raw_body = await request.body()

    expected_app_secret = (settings.meta_app_secret or "").strip()
    if not expected_app_secret:
        logger.error("META_APP_SECRET não configurado; bloqueando webhook Meta.")
        raise HTTPException(status_code=503, detail="Meta webhook signature secret is not configured.")

    if not verify_meta_signature(raw_body, x_hub_signature_256, expected_app_secret):
        raise HTTPException(status_code=401, detail="Invalid Meta webhook signature.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    statuses = extract_meta_statuses(payload)
    for st in statuses:
        masked_recipient = mask_phone(st.get("recipient_id"))
        _record_meta_event(
            "meta_status",
            id=st.get("id"),
            status=st.get("status"),
            recipient_id=masked_recipient,
            errors=st.get("errors"),
        )
        if st.get("status") == "failed" or st.get("errors"):
            logger.error("Meta webhook status FAILED para %s: %s", masked_recipient, st.get("errors"))
        else:
            logger.info("Meta webhook status=%s para %s (id=%s)", st.get("status"), masked_recipient, st.get("id"))

    if statuses:
        await _handle_meta_notification_statuses(statuses)

    parsed_messages = parse_meta_webhook(payload)
    if not parsed_messages:
        return {"status": "ignored", "reason": "status_or_unsupported_event", "statuses": len(statuses)}

    results = []
    for parsed in parsed_messages:
        _record_meta_event(
            "inbound_parsed",
            sender=mask_phone(parsed.sender_phone),
            text_length=len(parsed.text) if parsed.text else 0,
            is_audio=parsed.is_audio,
            msg_id=parsed.message_id,
        )
        results.append(await _process_parsed_whatsapp_message(parsed))

    return {"status": "ok", "processed": len(results), "results": results}


@app.get("/admin/meta-debug")
def meta_debug(
    x_admin_token: str | None = Header(None, alias="X-Admin-Token"),
    auth: AuthContext | None = Depends(get_optional_auth),
):
    """Return non-secret Meta Cloud API diagnostics for agency admins or X-Admin-Token callers."""
    if x_admin_token is not None:
        expected_token = (settings.admin_debug_token or "").strip()
        if not expected_token:
            raise HTTPException(status_code=503, detail="Admin debug token is not configured.")
        if not hmac.compare_digest(x_admin_token.strip(), expected_token):
            raise HTTPException(status_code=401, detail="Unauthorized debug token.")
    elif auth is not None:
        if not auth.is_agency_admin:
            raise HTTPException(status_code=403, detail="Acesso restrito a administradores da agência.")
    else:
        raise HTTPException(status_code=401, detail="Unauthorized debug token.")

    return {
        "whatsapp_provider": type(whatsapp_gateway).__name__,
        "configured_provider_setting": settings.whatsapp_provider,
        "meta_phone_number_id_suffix": settings.meta_phone_number_id[-4:] if settings.meta_phone_number_id else None,
        "meta_token_present": bool(settings.meta_access_token),
        "meta_app_secret_set": bool(settings.meta_app_secret),
        "recent_events": list(_recent_meta_events),
    }
