"""Application configuration module using pydantic-settings."""

from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Base directory of the project
BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env file."""

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # General Environment
    environment: Literal["development", "production", "test"] = "development"
    port: int = 8000
    host: str = "127.0.0.1"
    log_level: str = "INFO"

    # LLM Settings
    llm_provider: Literal["gemini", "claude"] = "gemini"
    gemini_api_key: str = Field(default="", description="Google AI Studio API key")
    gemini_model: str = "gemini-4-hydrogen"
    gemini_fallback_models: str = Field(
        default="gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-4-hydrogen",
        description="Comma-separated ordered fallback Gemini model IDs",
    )
    gemini_thinking_level: str = Field(
        default="low",
        description="Thinking level passed via generation_config (low, medium, high)",
    )
    gemini_max_retries: int = Field(
        default=1,
        ge=0,
        le=5,
        description="Max retries per model for transient errors before trying fallback",
    )
    gemini_timeout_seconds: float = Field(
        default=20.0,
        gt=0.0,
        description="HTTP timeout in seconds per Gemini API request",
    )
    anthropic_api_key: str = Field(default="", description="Anthropic API key")

    # Database
    database_url: str = "sqlite:///./clinic_bot.db"

    # WhatsApp Provider Selection ("auto", "meta", "evolution", "mock")
    whatsapp_provider: Literal["auto", "meta", "evolution", "mock"] = "auto"

    # Evolution API (WhatsApp Gateway - Phase 6)
    evolution_api_url: str = "http://localhost:8080"
    evolution_api_key: str = ""
    evolution_instance_name: str = "clinica_instancia"
    webhook_secret: str = Field(default="", description="Shared secret for Evolution webhook authentication")
    admin_debug_token: str = Field(
        default="",
        description="Dedicated token for /admin/meta-debug and administrative automation endpoints",
    )

    # Official Meta WhatsApp Business Cloud API
    meta_access_token: str = Field(default="", description="Meta Graph API Access Token")
    meta_phone_number_id: str = Field(default="", description="Meta WhatsApp Phone Number ID")
    meta_waba_id: str = Field(default="", description="Meta WhatsApp Business Account ID")
    meta_verify_token: str = Field(
        default="",
        description="Token used by Meta GET /webhook/meta challenge verification",
    )
    meta_app_secret: str = Field(
        default="",
        description="Meta App Secret required for X-Hub-Signature-256 webhook validation",
    )
    meta_api_version: str = "v21.0"
    meta_handoff_template_name: str = Field(
        default="alerta_transbordo_clinica",
        description="Default Meta Utility template name for human handoff reception alerts (131047 fallback)",
    )
    meta_lead_template_name: str = Field(
        default="alerta_novo_lead_clinica",
        description="Default Meta Utility template name for qualified lead reception alerts (131047 fallback)",
    )
    meta_booking_confirmation_template_name: str = Field(
        default="confirmacao_agendamento_clinica",
        description="Default Meta Utility template name for patient appointment confirmation (131047 fallback)",
    )
    meta_reminder_template_name: str = Field(
        default="lembrete_consulta_clinica",
        description="Default Meta Utility template name for 24h/2h appointment reminders",
    )
    meta_template_language: str = Field(
        default="pt_BR",
        description="Default Meta Message Template language code",
    )

    # Google Calendar & Scheduling (Phase 15)
    google_service_account_json: str = Field(
        default="",
        description="Google Service Account JSON string used to access shared clinic Google Calendars",
    )
    google_service_account_file: str = Field(
        default="",
        description="Optional path to Google Service Account JSON file on disk (fallback when JSON env is empty)",
    )
    reminder_scheduler_enabled: bool = Field(
        default=True,
        description="Enable background periodic polling for appointment sync and 24h/2h reminders",
    )
    reminder_poll_interval_seconds: int = Field(
        default=300,
        ge=15,
        le=3600,
        description="Interval in seconds between background reminder scheduler sweeps",
    )

    # Active Client (name of the YAML file in clients/ without extension)
    active_client: str = "clinica_exemplo"

    # Dashboard Authentication & Sessions (Wave 3)
    admin_username: str = Field(default="admin", description="Bootstrap agency administrator username")
    admin_password_hash: str = Field(
        default="",
        description="scrypt password hash for bootstrap agency administrator (generated via scripts/create_user.py)",
    )
    session_secret_key: str = Field(
        default="",
        description="Dedicated secret key for session token signing and server integrity",
    )
    lgpd_retention_days: int = Field(
        default=90,
        ge=1,
        le=3650,
        description="LGPD retention window in days before purging old patient conversations and leads",
    )

    @property
    def client_yaml_path(self) -> Path:
        """Returns the absolute path to the active client YAML file."""
        return BASE_DIR / "clients" / f"{self.active_client}.yaml"

    @property
    def gemini_fallback_list(self) -> list[str]:
        """Return ordered list of fallback Gemini models configured via env."""
        return [item.strip() for item in self.gemini_fallback_models.split(",") if item.strip()]


settings = Settings()
