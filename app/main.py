"""Main FastAPI application entrypoint."""

import hmac
import json
import logging
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Form, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.bot.clinic_config import (
    ClinicConfig,
    ClinicInfo,
    ServiceItem,
    clinic_record_to_config,
    list_available_clinics,
    load_clinic_by_slug,
    slugify_clinic_name,
)
from app.bot.orchestrator import ConversationOrchestrator
from app.config import settings
from app.db.database import SessionLocal, engine, init_db
from app.db.models import ClinicModel
from app.db.repository import ChatbotRepository
from app.services.export_service import export_leads_to_csv
from app.services.guide_service import (
    build_live_rules_snapshot,
    build_onboarding_playbook,
    build_roadmap_timeline,
    list_guide_documents,
    load_guide_document,
)
from app.services.lead_service import mask_phone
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


def _record_meta_event(kind: str, **details) -> None:
    """Record non-secret WhatsApp/Meta diagnostic events in a bounded ring buffer."""
    _recent_meta_events.appendleft(
        {
            "ts": datetime.now(timezone.utc).isoformat(),
            "kind": kind,
            **details,
        }
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle events: initialize database tables and seed YAML clinics on startup."""
    init_db()
    db = SessionLocal()
    try:
        ChatbotRepository(db).sync_yaml_clinics_to_db(
            active_slug=settings.active_client,
            default_phone_number_id=settings.meta_phone_number_id,
        )
    finally:
        db.close()
    yield


# Create FastAPI instance
app = FastAPI(
    title="Clinic WhatsApp Bot API",
    description="MVP de Chatbot com IA para atendimento de clínicas estéticas e odontológicas.",
    version="0.1.0",
    lifespan=lifespan,
)

# Setup Jinja2 template directory
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# Global orchestrator and WhatsApp components
web_orchestrator = ConversationOrchestrator()
_clinic_orchestrators: dict[str, ConversationOrchestrator] = {
    settings.active_client: web_orchestrator,
}
whatsapp_gateway = get_whatsapp_gateway()
debouncer = MessageDebouncer(delay_seconds=2.0)

HANDOFF_REASON_LABELS: dict[str, str] = {
    "health_urgency": "Urgência ou dor relatada",
    "complaint": "Reclamação ou insatisfação",
    "human_requested": "Solicitação de atendente humano",
    "price_negotiation": "Negociação de valor ou desconto",
    "human_intervention_from_me": "Intervenção manual da recepção (fromMe)",
    "not_understood_twice": "2 turnos consecutivos sem compreensão",
    "llm_unavailable": "Indisponibilidade momentânea da IA",
    "llm_json_error": "Erro estrutural na resposta da IA",
    "already_handed_off": "Conversa já aguardando atendimento humano",
}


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
        services_rows.append(
            {
                "name": svc.get("name", ""),
                "description": svc.get("description", ""),
                "price_mode": "eval" if price is None else "fixed",
                "price_str": "" if price is None else f"{float(price):.2f}",
            }
        )
    if not services_rows:
        services_rows.append({"name": "", "description": "", "price_mode": "eval", "price_str": ""})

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
        "is_active": True,
        "is_default": False,
        "services": [
            {"name": "", "description": "", "price_mode": "eval", "price_str": ""},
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
    is_active_raw: str,
    is_default_raw: bool,
    service_name: list[str],
    service_description: list[str],
    service_price_mode: list[str],
    service_price: list[str],
    force_slug: str | None = None,
) -> tuple[str, ClinicConfig, str | None, bool, bool, dict]:
    """Validate and convert clinic form fields into ClinicConfig + metadata."""
    resolved_slug = force_slug or (slug.strip() or slugify_clinic_name(name))
    is_active = str(is_active_raw).lower() in {"true", "1", "yes", "on"}

    row_count = max(len(service_name), len(service_description), len(service_price_mode), len(service_price))
    services_form_rows: list[dict] = []
    parsed_services: list[ServiceItem] = []

    for idx in range(row_count):
        s_name = service_name[idx].strip() if idx < len(service_name) else ""
        s_desc = service_description[idx].strip() if idx < len(service_description) else ""
        s_mode = service_price_mode[idx].strip() if idx < len(service_price_mode) else "eval"
        s_price = service_price[idx].strip() if idx < len(service_price) else ""

        if not s_name and not s_desc and not s_price:
            continue

        services_form_rows.append(
            {
                "name": s_name,
                "description": s_desc,
                "price_mode": "eval" if s_mode == "eval" else "fixed",
                "price_str": "" if s_mode == "eval" else s_price,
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
            if parsed_price <= 0:
                raise ValueError(f"O valor do serviço '{s_name}' deve ser maior que zero.")

        parsed_services.append(ServiceItem(name=s_name, description=s_desc, price=parsed_price))

    if not services_form_rows:
        services_form_rows = [{"name": "", "description": "", "price_mode": "eval", "price_str": ""}]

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

    payments = _parse_lines_or_commas(payment_methods_text)
    prohibited = [line.strip() for line in (prohibited_topics_text or "").splitlines() if line.strip()]

    try:
        config = ClinicConfig(
            clinic=ClinicInfo(
                name=form_snapshot["name"],
                address=form_snapshot["address"],
                phone=form_snapshot["phone"],
                notification_phone=form_snapshot["notification_phone"],
                business_hours=form_snapshot["business_hours"],
                tone_of_voice=form_snapshot["tone_of_voice"],
                cancellation_policy=form_snapshot["cancellation_policy"],
                additional_details=form_snapshot["additional_details"],
                payment_methods=payments,
            ),
            services=parsed_services,
            prohibited_topics=prohibited,
        )
    except ValidationError as err:
        raise ValueError(f"Dados da clínica inválidos: {err}") from err

    return (
        resolved_slug,
        config,
        form_snapshot["meta_phone_number_id"] or None,
        is_active,
        bool(is_default_raw),
        form_snapshot,
    )


def _load_clinic_config_for_slug(slug: str) -> ClinicConfig:
    """Resolve ClinicConfig from database first, falling back to YAML."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        _ensure_clinics_seeded(repo)
        record = repo.get_clinic_by_slug(slug)
        if record is not None:
            return clinic_record_to_config(record)
    finally:
        db.close()
    return load_clinic_by_slug(slug)


def _get_orchestrator_with_config(slug: str, cfg: ClinicConfig) -> ConversationOrchestrator:
    """Get or refresh an orchestrator instance for a clinic slug with the latest ClinicConfig."""
    if slug == settings.active_client:
        if web_orchestrator.session_factory is SessionLocal:
            web_orchestrator.clinic_config = cfg
        return web_orchestrator

    if slug not in _clinic_orchestrators:
        _clinic_orchestrators[slug] = ConversationOrchestrator(
            clinic_config=cfg,
            llm_provider=web_orchestrator.llm_provider,
            session_factory=web_orchestrator.session_factory,
            lead_service=web_orchestrator.lead_service,
            rate_limiter=web_orchestrator.rate_limiter,
        )
    else:
        _clinic_orchestrators[slug].clinic_config = cfg
    return _clinic_orchestrators[slug]


def _get_orchestrator_for_slug(clinic_slug: str | None) -> ConversationOrchestrator:
    """Return ConversationOrchestrator for the requested clinic slug (DB or YAML)."""
    slug = (clinic_slug or settings.active_client).strip() or settings.active_client
    cfg = _load_clinic_config_for_slug(slug)
    return _get_orchestrator_with_config(slug, cfg)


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
    """Return unified clinic entries from DB (and YAML fallback) for UI selectors."""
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
    return list_available_clinics()


def _build_runtime_health() -> dict:
    """Build non-secret infrastructure and Meta event summary for dashboard display."""
    dialect = engine.dialect.name
    if dialect == "postgresql":
        db_label = "PostgreSQL (Nuvem)"
    elif dialect == "sqlite":
        db_label = "SQLite (Local)"
    else:
        db_label = dialect.title()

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
    """Health check endpoint to verify that the application is running and healthy."""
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


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    """Operational dashboard rendered with Python + Jinja2 + HTMX + Tailwind CSS."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        _ensure_clinics_seeded(repo)
        db_clinics = repo.list_clinics()
        available_clinics = _list_clinic_choices(repo)
        clinic_names = sorted(
            {c["name"] for c in available_clinics} | set(repo.list_clinic_names())
        )
        default_clinic = repo.get_default_clinic()
        selected_slug = default_clinic.slug if default_clinic else settings.active_client
        form_data = _clinic_model_to_form_data(default_clinic) if default_clinic else _empty_clinic_form_data()

        metrics = repo.get_agency_metrics(exclude_sandbox=True)
        conversations = repo.list_conversations(exclude_sandbox=True, limit=50)
        initial_detail = (
            repo.get_conversation_detail(conversations[0]["id"]) if conversations else None
        )
        leads = repo.list_leads(exclude_sandbox=True)
        runtime = _build_runtime_health()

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
                "is_new": default_clinic is None,
                "status_message": None,
                "error_message": None,
                "form_error": None,
                "metrics": metrics,
                "runtime": runtime,
                "conversations": conversations,
                "selected_id": conversations[0]["id"] if conversations else None,
                "detail": initial_detail,
                "leads": leads,
                "include_sandbox": False,
                "status_filter": "all",
                "handoff_labels": HANDOFF_REASON_LABELS,
            },
        )
    finally:
        db.close()


@app.get("/dashboard/overview", response_class=HTMLResponse)
def dashboard_overview_partial(
    request: Request,
    clinic: str | None = None,
    include_sandbox: bool = False,
):
    """Return HTMX partial with real runtime health and filtered operational metrics."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        available_clinics = _list_clinic_choices(repo)
        clinic_name = _resolve_clinic_filter(clinic, available_clinics)
        metrics = repo.get_agency_metrics(
            clinic_name=clinic_name,
            exclude_sandbox=not include_sandbox,
        )
        return templates.TemplateResponse(
            request=request,
            name="partials/overview.html",
            context={
                "metrics": metrics,
                "runtime": _build_runtime_health(),
                "include_sandbox": include_sandbox,
                "handoff_labels": HANDOFF_REASON_LABELS,
            },
        )
    finally:
        db.close()


@app.get("/dashboard/conversations", response_class=HTMLResponse)
def dashboard_conversations_partial(
    request: Request,
    clinic: str | None = None,
    status: str = "all",
    include_sandbox: bool = False,
    selected_id: int | None = None,
):
    """Return HTMX partial listing conversations with handoff prioritization."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        available_clinics = _list_clinic_choices(repo)
        clinic_name = _resolve_clinic_filter(clinic, available_clinics)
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
    finally:
        db.close()


@app.get("/dashboard/conversations/{conversation_id}", response_class=HTMLResponse)
def dashboard_conversation_detail_partial(request: Request, conversation_id: int):
    """Return HTMX partial showing full message history and lead summary for a conversation."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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
    finally:
        db.close()


@app.post("/dashboard/conversations/{conversation_id}/reactivate", response_class=HTMLResponse)
def dashboard_reactivate_conversation(request: Request, conversation_id: int):
    """Reactivate a paused/handed-off conversation back to bot control with 1 click."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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

        for orch in _clinic_orchestrators.values():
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
    finally:
        db.close()


@app.post("/dashboard/conversations/{conversation_id}/reset-context", response_class=HTMLResponse)
def dashboard_reset_conversation_context(request: Request, conversation_id: int):
    """Reset the LLM context window for a conversation while preserving visual audit logs."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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

        for orch in _clinic_orchestrators.values():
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
    finally:
        db.close()


@app.get("/dashboard/clinic-info", response_class=HTMLResponse)
def dashboard_clinic_info_partial(
    request: Request,
    clinic_slug: str = settings.active_client,
):
    """Return HTMX partial displaying read-only clinic configuration from DB or YAML."""
    try:
        clinic_cfg = _load_clinic_config_for_slug(clinic_slug)
        error_message = None
    except (ValueError, FileNotFoundError) as err:
        clinic_cfg = None
        error_message = str(err)

    return templates.TemplateResponse(
        request=request,
        name="partials/clinic_inspector.html",
        context={
            "clinic_cfg": clinic_cfg,
            "clinic_slug": clinic_slug,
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
    is_active: str,
    is_default: bool,
    service_name: list[str],
    service_description: list[str],
    service_price_mode: list[str],
    service_price: list[str],
) -> dict:
    """Preserve user-entered clinic form fields when returning a 422 validation error."""
    row_count = max(1, len(service_name), len(service_description))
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
        "is_active": str(is_active).lower() in {"true", "1", "yes", "on"},
        "is_default": bool(is_default),
        "services": [
            {
                "name": service_name[i] if i < len(service_name) else "",
                "description": service_description[i] if i < len(service_description) else "",
                "price_mode": service_price_mode[i] if i < len(service_price_mode) else "eval",
                "price_str": service_price[i] if i < len(service_price) else "",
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
def dashboard_clinics_list(request: Request, selected_slug: str | None = None):
    """Render persisted clinics manager and active editor form."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        return _render_clinics_manager(request, repo, selected_slug=selected_slug)
    finally:
        db.close()


@app.get("/dashboard/clinics/new", response_class=HTMLResponse)
def dashboard_clinics_new_form(request: Request):
    """Render blank form to create a new clinic via UI."""
    return templates.TemplateResponse(
        request=request,
        name="partials/clinic_form.html",
        context={
            "form_data": _empty_clinic_form_data(),
            "is_new": True,
            "form_error": None,
        },
    )


@app.get("/dashboard/clinics/{slug}/edit", response_class=HTMLResponse)
def dashboard_clinics_edit_form(request: Request, slug: str):
    """Render pre-filled form to edit an existing clinic in DB."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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
                "is_new": False,
                "form_error": None,
            },
        )
    finally:
        db.close()


@app.post("/dashboard/clinics", response_class=HTMLResponse)
def dashboard_create_clinic(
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
    is_active: str = Form("true"),
    is_default: bool = Form(default=False),
    service_name: list[str] = Form(default=[]),
    service_description: list[str] = Form(default=[]),
    service_price_mode: list[str] = Form(default=[]),
    service_price: list[str] = Form(default=[]),
):
    """Create a new clinic directly from the web dashboard and persist in DB."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        _ensure_clinics_seeded(repo)
        try:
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
                is_active_raw=is_active,
                is_default_raw=is_default,
                service_name=service_name,
                service_description=service_description,
                service_price_mode=service_price_mode,
                service_price=service_price,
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
                is_active=is_active,
                is_default=is_default,
                service_name=service_name,
                service_description=service_description,
                service_price_mode=service_price_mode,
                service_price=service_price,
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
    finally:
        db.close()


@app.post("/dashboard/clinics/{slug}", response_class=HTMLResponse)
def dashboard_update_clinic(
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
    is_active: str = Form("true"),
    is_default: bool = Form(default=False),
    service_name: list[str] = Form(default=[]),
    service_description: list[str] = Form(default=[]),
    service_price_mode: list[str] = Form(default=[]),
    service_price: list[str] = Form(default=[]),
):
    """Update an existing clinic in DB directly from the web dashboard."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        _ensure_clinics_seeded(repo)
        try:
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
                is_active_raw=is_active,
                is_default_raw=is_default,
                service_name=service_name,
                service_description=service_description,
                service_price_mode=service_price_mode,
                service_price=service_price,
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
                is_active=is_active,
                is_default=is_default,
                service_name=service_name,
                service_description=service_description,
                service_price_mode=service_price_mode,
                service_price=service_price,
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
    finally:
        db.close()


@app.post("/dashboard/clinics/{slug}/toggle-active", response_class=HTMLResponse)
def dashboard_toggle_clinic_active(request: Request, slug: str):
    """Activate or deactivate a clinic from the web dashboard."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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
    finally:
        db.close()


@app.post("/dashboard/clinics/{slug}/set-default", response_class=HTMLResponse)
def dashboard_set_default_clinic(request: Request, slug: str):
    """Set a clinic as the active default fallback for inbound messages."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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
    finally:
        db.close()


@app.get("/dashboard/clinic-options", response_class=HTMLResponse)
def dashboard_clinic_options(
    request: Request,
    target: str = "filter",
    selected: str = "",
):
    """Return <option> elements for global filter or simulator clinic selectors."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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
    finally:
        db.close()


@app.get("/dashboard/guide", response_class=HTMLResponse)
def dashboard_guide(request: Request):
    """Render full interactive Knowledge Hub, live rules, roadmap timeline, and onboarding playbook."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        _ensure_clinics_seeded(repo)
        clinics = repo.list_clinics()
        total_clinics = len(clinics)
        active_clinics = sum(1 for c in clinics if c.is_active)
    finally:
        db.close()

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
def dashboard_guide_document(request: Request, doc_key: str):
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


@app.post("/chat", response_class=HTMLResponse)
def chat_message(
    request: Request,
    message: str = Form(...),
    session_id: str = Form("web_user"),
    from_me: bool = Form(default=False),
    clinic_slug: str = Form(default=settings.active_client),
):
    """Process a simulator chat message via HTMX with staff fromMe and multi-clinic support."""
    cleaned = message.strip()
    if not cleaned:
        return HTMLResponse("")

    try:
        orchestrator = _get_orchestrator_for_slug(clinic_slug)
    except (ValueError, FileNotFoundError) as err:
        raise HTTPException(status_code=404, detail=str(err))

    response = orchestrator.process_message(
        user_text=cleaned,
        session_id=session_id,
        user_phone="5511999998888",
        from_me=from_me,
    )

    if from_me and response.handoff_reason == "human_intervention_from_me":
        mode = "staff_from_me"
    elif cleaned.lower() in {"#reativar", "/reativar", "!reativar", "#bot", "reativar bot"}:
        mode = "reactivated"
    else:
        mode = "patient_turn"

    return templates.TemplateResponse(
        request=request,
        name="partials/chat_messages.html",
        context={
            "mode": mode,
            "cleaned": cleaned,
            "response": response,
        },
    )


@app.post("/chat/reset", response_class=HTMLResponse)
def reset_chat(
    request: Request,
    session_id: str = Form("web_user"),
    clinic_slug: str = Form(default=settings.active_client),
):
    """Reset the web simulator conversation session."""
    try:
        orchestrator = _get_orchestrator_for_slug(clinic_slug)
    except (ValueError, FileNotFoundError):
        orchestrator = web_orchestrator

    orchestrator.reset_session(session_id)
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
):
    """Return an HTMX partial HTML table of captured leads with optional clinic and sandbox filtering."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        available_clinics = _list_clinic_choices(repo)
        clinic_name = _resolve_clinic_filter(clinic, available_clinics)
        leads = repo.list_leads(
            clinic_name=clinic_name,
            exclude_sandbox=not include_sandbox,
        )
        return templates.TemplateResponse(
            request=request,
            name="partials/leads_table.html",
            context={"leads": leads},
        )
    finally:
        db.close()


@app.get("/leads/export.csv")
def export_leads_csv(
    clinic: str | None = None,
    include_sandbox: bool = True,
):
    """Download leads as a CSV spreadsheet encoded in UTF-8 with BOM for Excel."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        available_clinics = _list_clinic_choices(repo)
        clinic_name = _resolve_clinic_filter(clinic, available_clinics)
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
    finally:
        db.close()


@app.get("/metrics")
@app.get("/api/metrics")
def get_metrics(clinic: str | None = None, include_sandbox: bool = True):
    """Return consolidated agency metrics for conversations, leads, conversions, and handoffs."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        available_clinics = _list_clinic_choices(repo)
        clinic_name = _resolve_clinic_filter(clinic, available_clinics)
        return repo.get_agency_metrics(
            clinic_name=clinic_name,
            exclude_sandbox=not include_sandbox,
        )
    finally:
        db.close()


@app.get("/admin/init-evolution-schema")
def init_evolution_schema():
    """Create dedicated 'evolution' schema in PostgreSQL for Evolution API."""
    db = SessionLocal()
    try:
        from sqlalchemy import text
        bind = db.get_bind()
        if bind.dialect.name == "postgresql":
            db.execute(text("CREATE SCHEMA IF NOT EXISTS evolution;"))
            db.commit()
            return {"status": "success", "message": "Schema 'evolution' criado com sucesso no PostgreSQL!"}
        return {"status": "success", "message": "Ambiente local (SQLite) não requer schemas separados."}
    except Exception as e:
        logger.error("Erro ao criar schema evolution: %s", e)
        return {"status": "error", "detail": str(e)}
    finally:
        db.close()



def _resolve_inbound_target(parsed: ParsedWebhookMessage) -> tuple[ConversationOrchestrator, str, str | None, str]:
    """Resolve target orchestrator, isolated session_id, Meta phone_number_id, and clinic_slug."""
    inbound_phone_id = (parsed.instance or "").strip() or None
    if web_orchestrator.session_factory is not SessionLocal:
        return web_orchestrator, parsed.sender_phone, inbound_phone_id, settings.active_client

    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        _ensure_clinics_seeded(repo)
        matched = repo.get_clinic_by_phone_number_id(inbound_phone_id) if inbound_phone_id else None
        if matched is not None:
            cfg = clinic_record_to_config(matched)
            orch = _get_orchestrator_with_config(matched.slug, cfg)
            session_id = parsed.sender_phone if matched.is_default else f"{matched.slug}:{parsed.sender_phone}"
            return orch, session_id, matched.meta_phone_number_id or inbound_phone_id, matched.slug

        default_clinic = repo.get_default_clinic()
        if default_clinic is not None:
            cfg = clinic_record_to_config(default_clinic)
            orch = _get_orchestrator_with_config(default_clinic.slug, cfg)
            return orch, parsed.sender_phone, inbound_phone_id or default_clinic.meta_phone_number_id, default_clinic.slug
    finally:
        db.close()

    return web_orchestrator, parsed.sender_phone, inbound_phone_id, settings.active_client


async def _send_whatsapp_reply(phone: str, reply: str, phone_number_id: str | None = None) -> None:
    """Send a reply via the active WhatsApp gateway (supporting per-clinic Meta phone_number_id)."""
    gateway = whatsapp_gateway
    if (
        isinstance(whatsapp_gateway, MetaCloudGateway)
        and phone_number_id
        and phone_number_id.strip()
        and phone_number_id.strip() != whatsapp_gateway.phone_number_id
    ):
        gateway = MetaCloudGateway(
            access_token=whatsapp_gateway.access_token,
            phone_number_id=phone_number_id.strip(),
            api_version=whatsapp_gateway.api_version,
            timeout=whatsapp_gateway.timeout,
            max_retries=whatsapp_gateway.max_retries,
            transport=whatsapp_gateway.transport,
        )

    result = await gateway.send_text_message(to_phone=phone, text=reply)
    _record_meta_event(
        "outbound_result",
        gateway=type(gateway).__name__,
        phone_number_id=phone_number_id,
        to_phone=phone,
        success=result.success,
        message_id=result.message_id,
        error=result.error,
        reply_preview=reply[:80],
    )
    if not result.success:
        logger.error("Falha ao enviar resposta WhatsApp para %s: %s", phone, result.error)
    else:
        logger.info(
            "Resposta WhatsApp enviada para %s (gateway=%s, id=%s).",
            phone,
            type(gateway).__name__,
            result.message_id,
        )


async def _process_parsed_whatsapp_message(parsed: ParsedWebhookMessage) -> dict:
    """Shared inbound WhatsApp handler for Evolution API and Meta Cloud API."""
    if not parsed.is_valid or not parsed.sender_phone:
        return {"status": "ignored", "reason": "unsupported_or_invalid_event"}

    orchestrator, session_id, target_phone_number_id, clinic_slug = _resolve_inbound_target(parsed)

    # 1. Staff intervention from clinic WhatsApp phone (fromMe = True)
    if parsed.from_me:
        orchestrator.process_message(
            user_text=parsed.text or "",
            session_id=session_id,
            user_phone=parsed.sender_phone,
            external_message_id=parsed.message_id,
            from_me=True,
        )
        return {"status": "staff_intervention_recorded", "paused": True, "clinic": clinic_slug}

    # 2. Audio message handling
    media_lookup_id = parsed.media_id or parsed.message_id
    if parsed.is_audio and media_lookup_id:
        try:
            audio_bytes = await whatsapp_gateway.fetch_media_bytes(media_lookup_id)
        except Exception as e:
            logger.warning("Falha ao baixar áudio do WhatsApp: %s", e)
            audio_bytes = b""

        bot_response = orchestrator.process_audio_message(
            audio_bytes=audio_bytes,
            mime_type=parsed.audio_mimetype or "audio/ogg",
            session_id=session_id,
            user_phone=parsed.sender_phone,
            external_message_id=parsed.message_id,
        )
        if bot_response.reply:
            await _send_whatsapp_reply(parsed.sender_phone, bot_response.reply, phone_number_id=target_phone_number_id)
        else:
            _record_meta_event("reply_skipped", to_phone=parsed.sender_phone, reason="empty_reply_audio")
        return {"status": "audio_processed", "reply_sent": bool(bot_response.reply), "clinic": clinic_slug}

    # 3. Text message handling with debouncing (isolated per clinic + phone)
    async def flush_debounced(phone: str, text: str, last_id: str | None):
        bot_response = orchestrator.process_message(
            user_text=text,
            session_id=session_id,
            user_phone=phone,
            external_message_id=last_id,
        )
        if bot_response.reply:
            await _send_whatsapp_reply(phone, bot_response.reply, phone_number_id=target_phone_number_id)
        else:
            _record_meta_event("reply_skipped", to_phone=phone, reason="empty_reply_or_duplicate")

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
    secret: str | None = None,
    apikey: str | None = Header(None),
    x_webhook_secret: str | None = Header(None),
):
    """Secure webhook endpoint for receiving WhatsApp messages from Evolution API v2."""
    provided_secret = secret or apikey or x_webhook_secret
    if settings.webhook_secret and provided_secret != settings.webhook_secret:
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
    expected_token = settings.meta_verify_token or settings.webhook_secret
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

    if settings.meta_app_secret and not verify_meta_signature(
        raw_body, x_hub_signature_256, settings.meta_app_secret
    ):
        raise HTTPException(status_code=401, detail="Invalid Meta webhook signature.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    statuses = extract_meta_statuses(payload)
    for st in statuses:
        _record_meta_event("meta_status", **st)
        if st.get("status") == "failed" or st.get("errors"):
            logger.error("Meta webhook status FAILED para %s: %s", st.get("recipient_id"), st.get("errors"))
        else:
            logger.info("Meta webhook status=%s para %s (id=%s)", st.get("status"), st.get("recipient_id"), st.get("id"))

    parsed_messages = parse_meta_webhook(payload)
    if not parsed_messages:
        return {"status": "ignored", "reason": "status_or_unsupported_event", "statuses": len(statuses)}

    results = []
    for parsed in parsed_messages:
        _record_meta_event(
            "inbound_parsed",
            sender=parsed.sender_phone,
            text=parsed.text[:80] if parsed.text else None,
            is_audio=parsed.is_audio,
            msg_id=parsed.message_id,
        )
        results.append(await _process_parsed_whatsapp_message(parsed))

    return {"status": "ok", "processed": len(results), "results": results}


@app.get("/admin/meta-debug")
def meta_debug(
    secret: str | None = None,
    x_webhook_secret: str | None = Header(None),
):
    """Return non-secret Meta Cloud API diagnostics and recent webhook/delivery events."""
    provided_secret = secret or x_webhook_secret
    valid_secrets = {s for s in (settings.meta_verify_token, settings.webhook_secret) if s}
    if valid_secrets and provided_secret not in valid_secrets:
        raise HTTPException(status_code=401, detail="Unauthorized debug secret.")

    return {
        "whatsapp_provider": type(whatsapp_gateway).__name__,
        "configured_provider_setting": settings.whatsapp_provider,
        "meta_phone_number_id_suffix": settings.meta_phone_number_id[-4:] if settings.meta_phone_number_id else None,
        "meta_token_present": bool(settings.meta_access_token),
        "meta_token_length": len(settings.meta_access_token.strip()) if settings.meta_access_token else 0,
        "meta_app_secret_set": bool(settings.meta_app_secret),
        "recent_events": list(_recent_meta_events),
    }
