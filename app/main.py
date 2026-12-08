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

from app.bot.clinic_config import list_available_clinics, load_clinic_by_slug
from app.bot.orchestrator import ConversationOrchestrator
from app.config import settings
from app.db.database import SessionLocal, engine, init_db
from app.db.repository import ChatbotRepository
from app.services.export_service import export_leads_to_csv
from app.services.lead_service import mask_phone
from app.whatsapp.debouncer import MessageDebouncer
from app.whatsapp.factory import get_whatsapp_gateway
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
    """Lifecycle events: initialize database tables on startup."""
    init_db()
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


def _get_orchestrator_for_slug(clinic_slug: str | None) -> ConversationOrchestrator:
    """Return cached ConversationOrchestrator for the requested YAML clinic slug."""
    slug = (clinic_slug or settings.active_client).strip() or settings.active_client
    if slug == settings.active_client:
        return web_orchestrator
    if slug not in _clinic_orchestrators:
        cfg = load_clinic_by_slug(slug)
        _clinic_orchestrators[slug] = ConversationOrchestrator(
            clinic_config=cfg,
            llm_provider=web_orchestrator.llm_provider,
            session_factory=web_orchestrator.session_factory,
            lead_service=web_orchestrator.lead_service,
            rate_limiter=web_orchestrator.rate_limiter,
        )
    return _clinic_orchestrators[slug]


def _resolve_clinic_filter(clinic: str | None, available_clinics: list[dict]) -> str | None:
    """Accept either clinic display name or YAML slug and normalize to clinic_name."""
    cleaned = (clinic or "").strip()
    if not cleaned:
        return None
    for item in available_clinics:
        if cleaned == item["slug"]:
            return item["name"]
    return cleaned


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
        available_clinics = list_available_clinics()
        clinic_names = sorted(
            {c["name"] for c in available_clinics} | set(repo.list_clinic_names())
        )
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
                "active_client": settings.active_client,
                "llm_provider": settings.llm_provider,
                "gemini_model": settings.gemini_model,
                "available_clinics": available_clinics,
                "clinic_names": clinic_names,
                "clinic_cfg": web_orchestrator.clinic_config,
                "clinic_slug": settings.active_client,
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
    available_clinics = list_available_clinics()
    clinic_name = _resolve_clinic_filter(clinic, available_clinics)
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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
    available_clinics = list_available_clinics()
    clinic_name = _resolve_clinic_filter(clinic, available_clinics)
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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
    """Return HTMX partial displaying read-only YAML clinic configuration."""
    try:
        clinic_cfg = load_clinic_by_slug(clinic_slug)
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
    available_clinics = list_available_clinics()
    clinic_name = _resolve_clinic_filter(clinic, available_clinics)
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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
    available_clinics = list_available_clinics()
    clinic_name = _resolve_clinic_filter(clinic, available_clinics)
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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
    available_clinics = list_available_clinics()
    clinic_name = _resolve_clinic_filter(clinic, available_clinics)
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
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



async def _send_whatsapp_reply(phone: str, reply: str) -> None:
    """Send a reply via the active WhatsApp gateway and log delivery issues."""
    result = await whatsapp_gateway.send_text_message(to_phone=phone, text=reply)
    _record_meta_event(
        "outbound_result",
        gateway=type(whatsapp_gateway).__name__,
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
            type(whatsapp_gateway).__name__,
            result.message_id,
        )


async def _process_parsed_whatsapp_message(parsed: ParsedWebhookMessage) -> dict:
    """Shared inbound WhatsApp handler for Evolution API and Meta Cloud API."""
    if not parsed.is_valid or not parsed.sender_phone:
        return {"status": "ignored", "reason": "unsupported_or_invalid_event"}

    # 1. Staff intervention from clinic WhatsApp phone (fromMe = True)
    if parsed.from_me:
        web_orchestrator.process_message(
            user_text=parsed.text or "",
            session_id=parsed.sender_phone,
            user_phone=parsed.sender_phone,
            external_message_id=parsed.message_id,
            from_me=True,
        )
        return {"status": "staff_intervention_recorded", "paused": True}

    # 2. Audio message handling
    media_lookup_id = parsed.media_id or parsed.message_id
    if parsed.is_audio and media_lookup_id:
        try:
            audio_bytes = await whatsapp_gateway.fetch_media_bytes(media_lookup_id)
        except Exception as e:
            logger.warning("Falha ao baixar áudio do WhatsApp: %s", e)
            audio_bytes = b""

        bot_response = web_orchestrator.process_audio_message(
            audio_bytes=audio_bytes,
            mime_type=parsed.audio_mimetype or "audio/ogg",
            session_id=parsed.sender_phone,
            user_phone=parsed.sender_phone,
            external_message_id=parsed.message_id,
        )
        if bot_response.reply:
            await _send_whatsapp_reply(parsed.sender_phone, bot_response.reply)
        else:
            _record_meta_event("reply_skipped", to_phone=parsed.sender_phone, reason="empty_reply_audio")
        return {"status": "audio_processed", "reply_sent": bool(bot_response.reply)}

    # 3. Text message handling with debouncing
    async def flush_debounced(phone: str, text: str, last_id: str | None):
        bot_response = web_orchestrator.process_message(
            user_text=text,
            session_id=phone,
            user_phone=phone,
            external_message_id=last_id,
        )
        if bot_response.reply:
            await _send_whatsapp_reply(phone, bot_response.reply)
        else:
            _record_meta_event("reply_skipped", to_phone=phone, reason="empty_reply_or_duplicate")

    if parsed.text:
        await debouncer.add_message(
            sender_phone=parsed.sender_phone,
            text=parsed.text,
            external_message_id=parsed.message_id,
            on_flush=flush_debounced,
        )

    return {"status": "received", "queued": True}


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
