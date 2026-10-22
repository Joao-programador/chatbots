"""Main FastAPI application entrypoint."""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from app.bot.orchestrator import ConversationOrchestrator
from app.config import settings
from app.db.database import SessionLocal, init_db
from app.db.repository import ChatbotRepository
from app.services.export_service import export_leads_to_csv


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

# Global orchestrator for web demo
web_orchestrator = ConversationOrchestrator()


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
