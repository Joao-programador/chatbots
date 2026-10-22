"""Main FastAPI application entrypoint."""

from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from app.bot.orchestrator import ConversationOrchestrator
from app.config import settings

# Create FastAPI instance
app = FastAPI(
    title="Clinic WhatsApp Bot API",
    description="MVP de Chatbot com IA para atendimento de clínicas estéticas e odontológicas.",
    version="0.1.0",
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
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "version": "0.1.0",
            "environment": settings.environment,
            "active_client": settings.active_client,
            "llm_provider": settings.llm_provider,
            "gemini_model": settings.gemini_model,
        },
    )


@app.post("/chat", response_class=HTMLResponse)
def chat_message(
    request: Request,
    message: str = Form(...),
    session_id: str = Form("web_user"),
):
    """Process a chat message via HTMX and return rendered message bubbles."""
    cleaned = message.strip()
    if not cleaned:
        return HTMLResponse("")

    response = web_orchestrator.process_message(
        user_text=cleaned,
        session_id=session_id,
        user_phone="5511999998888",
    )

    lead = response.lead_fields
    handoff_badge = (
        f'<span class="text-rose-400 font-bold">SIM ({response.handoff_reason})</span>'
        if response.handoff
        else '<span class="text-emerald-400">NÃO</span>'
    )

    return HTMLResponse(
        f"""
        <!-- Mensagem do Usuário -->
        <div class="flex justify-end mb-3">
            <div class="bg-emerald-600/90 text-white text-xs rounded-2xl rounded-tr-sm px-4 py-2.5 max-w-[80%] shadow">
                <p>{cleaned}</p>
            </div>
        </div>

        <!-- Resposta do Bot -->
        <div class="flex flex-col items-start mb-4">
            <div class="bg-slate-800 text-slate-100 text-xs rounded-2xl rounded-tl-sm px-4 py-3 max-w-[85%] shadow border border-slate-700/60 leading-relaxed whitespace-pre-line">
                {response.reply}
            </div>
            
            <!-- Bastidores / Diagnóstico HTMX -->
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
