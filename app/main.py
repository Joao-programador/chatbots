"""Main FastAPI application entrypoint."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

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
        },
    )
