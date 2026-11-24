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

from app.bot.orchestrator import ConversationOrchestrator
from app.config import settings
from app.db.database import SessionLocal, init_db
from app.db.repository import ChatbotRepository
from app.services.export_service import export_leads_to_csv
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
whatsapp_gateway = get_whatsapp_gateway()
debouncer = MessageDebouncer(delay_seconds=2.0)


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
        "whatsapp_provider": type(whatsapp_gateway).__name__,
    }


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    """Home dashboard rendered with Python + Jinja2 + HTMX + Tailwind CSS."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        leads = repo.list_leads()
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "version": "0.1.0",
                "environment": settings.environment,
                "active_client": settings.active_client,
                "llm_provider": settings.llm_provider,
                "gemini_model": settings.gemini_model,
                "leads": leads,
            },
        )
    finally:
        db.close()


@app.post("/chat", response_class=HTMLResponse)
def chat_message(
    request: Request,
    message: str = Form(...),
    session_id: str = Form("web_user"),
    from_me: bool = Form(default=False),
):
    """Process a chat message via HTMX with fromMe staff support and return rendered bubbles."""
    cleaned = message.strip()
    if not cleaned:
        return HTMLResponse("")

    response = web_orchestrator.process_message(
        user_text=cleaned,
        session_id=session_id,
        user_phone="5511999998888",
        from_me=from_me,
    )

    lead = response.lead_fields
    handoff_badge = (
        f'<span class="text-rose-400 font-bold">SIM ({response.handoff_reason})</span>'
        if response.handoff
        else '<span class="text-emerald-400 font-semibold">NÃO</span>'
    )

    # 1. Staff intervention from clinic WhatsApp (fromMe = True)
    if from_me and response.handoff_reason == "human_intervention_from_me":
        return HTMLResponse(
            f"""
            <!-- Mensagem enviada pela Recepcionista (fromMe) -->
            <div class="flex justify-start mb-2">
                <div class="bg-indigo-950/90 border border-indigo-700/70 text-indigo-100 text-xs rounded-2xl rounded-tl-sm px-4 py-3 max-w-[85%] shadow-lg">
                    <div class="flex items-center gap-1.5 text-[10px] font-semibold text-indigo-400 uppercase tracking-wider mb-1">
                        <span>👩‍⚕️ Recepcionista da Clínica (fromMe)</span>
                    </div>
                    <p class="leading-relaxed">{cleaned}</p>
                </div>
            </div>

            <!-- Banner de Pausa Automática -->
            <div class="my-3 text-center">
                <span class="inline-flex items-center gap-1.5 text-[11px] bg-amber-950/80 text-amber-300 border border-amber-800/70 px-3.5 py-1.5 rounded-full shadow">
                    <span>⏸️ <strong>Robô Pausado:</strong> A recepcionista assumiu a conversa. Para reativar o bot, envie <code>#reativar</code>.</span>
                </span>
            </div>
            """
        )

    # 2. Staff reactivation command confirmation
    if cleaned.lower() in {"#reativar", "/reativar", "!reativar", "#bot", "reativar bot"}:
        return HTMLResponse(
            f"""
            <!-- Comando de Reativação -->
            <div class="flex justify-end mb-2">
                <div class="bg-slate-700/80 text-white text-xs rounded-2xl rounded-tr-sm px-3.5 py-2 max-w-[80%] font-mono">
                    <p>{cleaned}</p>
                </div>
            </div>

            <!-- Alerta de Reativação Concluída -->
            <div class="my-3 text-center">
                <span class="inline-flex items-center gap-1.5 text-[11px] bg-emerald-950/90 text-emerald-300 border border-emerald-800/80 px-3.5 py-1.5 rounded-full shadow">
                    <span>▶️ <strong>Robô Reativado com Sucesso!</strong> O assistente virtual voltou a responder automaticamente.</span>
                </span>
            </div>
            """
        )

    # 3. Patient message and Bot response
    handoff_alert = ""
    if response.handoff:
        handoff_alert = f"""
        <div class="my-2.5 text-center">
            <span class="inline-flex items-center gap-1.5 text-[11px] bg-rose-950/80 text-rose-300 border border-rose-800/70 px-3.5 py-1.5 rounded-full shadow">
                <span>🚨 <strong>Transbordo Acionado:</strong> {response.handoff_reason} — Robô pausado para atendimento humano.</span>
            </span>
        </div>
        """

    return HTMLResponse(
        f"""
        <!-- Mensagem do Paciente -->
        <div class="flex justify-end mb-3">
            <div class="bg-emerald-600/90 text-white text-xs rounded-2xl rounded-tr-sm px-4 py-2.5 max-w-[80%] shadow">
                <p>{cleaned}</p>
            </div>
        </div>

        <!-- Banner de Transbordo (se acionado) -->
        {handoff_alert}

        <!-- Resposta do Bot -->
        <div class="flex flex-col items-start mb-4">
            <div class="bg-slate-800 text-slate-100 text-xs rounded-2xl rounded-tl-sm px-4 py-3 max-w-[85%] shadow border border-slate-700/60 leading-relaxed whitespace-pre-line">
                {response.reply}
            </div>
            
            <!-- Diagnóstico / Metadados HTMX -->
            <div class="mt-1.5 px-3 py-1 bg-slate-950/70 border border-slate-800/80 rounded-lg text-[10px] text-slate-400 flex flex-wrap gap-2 items-center">
                <span>🎯 Intenção: <strong class="text-sky-300">{response.intent}</strong></span>
                <span>•</span>
                <span>🚨 Transbordo: {handoff_badge}</span>
                <span>•</span>
                <span>👤 Lead: <span class="text-slate-300">{lead.name or "Pendente"}</span> | <span class="text-slate-300">{lead.desired_service or "A definir"}</span></span>
            </div>
        </div>
        """
    )


@app.post("/chat/reset", response_class=HTMLResponse)
def reset_chat(session_id: str = Form("web_user")):
    """Reset the web chat conversation session."""
    web_orchestrator.reset_session(session_id)
    return HTMLResponse(
        """
        <div class="text-center my-4">
            <span class="text-[11px] bg-slate-800/80 text-slate-400 px-3 py-1 rounded-full border border-slate-700/50">
                🔄 Conversa reiniciada. Envie uma mensagem para começar!
            </span>
        </div>
        """
    )


@app.get("/leads", response_class=HTMLResponse)
def list_leads_partial():
    """Return an HTMX partial HTML table of all captured leads."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        leads = repo.list_leads()

        if not leads:
            return HTMLResponse(
                """
                <div class="text-center py-6 text-slate-500 text-xs">
                    Nenhum lead qualificado no banco ainda. Converse com o bot para capturar!
                </div>
                """
            )

        rows = []
        for lead in leads:
            status_badge = (
                '<span class="px-2 py-0.5 text-[10px] bg-emerald-500/20 text-emerald-400 rounded-full font-semibold border border-emerald-500/30">Completo</span>'
                if lead.is_complete
                else '<span class="px-2 py-0.5 text-[10px] bg-amber-500/20 text-amber-400 rounded-full font-semibold border border-amber-500/30">Em qualificação</span>'
            )
            rows.append(
                f"""
                <tr class="border-b border-slate-800/60 hover:bg-slate-800/30 text-xs">
                    <td class="py-2.5 px-3 font-medium text-white">{lead.name or "Pendente"}</td>
                    <td class="py-2.5 px-3 text-slate-300">{lead.phone or "-"}</td>
                    <td class="py-2.5 px-3 text-slate-300">{lead.desired_service or "-"}</td>
                    <td class="py-2.5 px-3 text-center">{status_badge}</td>
                </tr>
                """
            )

        table_html = f"""
        <table class="w-full text-left border-collapse">
            <thead>
                <tr class="border-b border-slate-800 text-[11px] text-slate-400 font-semibold uppercase tracking-wider">
                    <th class="py-2 px-3">Paciente</th>
                    <th class="py-2 px-3">Telefone</th>
                    <th class="py-2 px-3">Serviço</th>
                    <th class="py-2 px-3 text-center">Status</th>
                </tr>
            </thead>
            <tbody>
                {"".join(rows)}
            </tbody>
        </table>
        """
        return HTMLResponse(table_html)
    finally:
        db.close()


@app.get("/leads/export.csv")
def export_leads_csv():
    """Download leads as a CSV spreadsheet encoded in UTF-8 with BOM for Excel."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        leads = repo.list_leads()
        csv_text = export_leads_to_csv(leads)
        # Encode with utf-8-sig (with BOM) for instant perfect formatting in Excel
        return Response(
            content=csv_text.encode("utf-8-sig"),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="leads_clinica.csv"'},
        )
    finally:
        db.close()


@app.get("/metrics")
@app.get("/api/metrics")
def get_metrics(clinic: str | None = None):
    """Return consolidated agency metrics for conversations, leads, conversions, and handoffs."""
    db = SessionLocal()
    try:
        repo = ChatbotRepository(db)
        return repo.get_agency_metrics(clinic_name=clinic)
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
