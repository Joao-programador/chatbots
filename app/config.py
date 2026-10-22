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
    gemini_model: str = "gemini-3.5-flash-lite"
    anthropic_api_key: str = Field(default="", description="Anthropic API key")

    # Database
    database_url: str = "sqlite:///./clinic_bot.db"

    # Evolution API (WhatsApp Gateway - Phase 6)
    evolution_api_url: str = "http://localhost:8080"
    evolution_api_key: str = ""
    evolution_instance_name: str = "clinica_instancia"
    webhook_secret: str = "segredo_para_validar_webhook"

    # Active Client (name of the YAML file in clients/ without extension)
    active_client: str = "clinica_exemplo"

    @property
    def client_yaml_path(self) -> Path:
        """Returns the absolute path to the active client YAML file."""
        return BASE_DIR / "clients" / f"{self.active_client}.yaml"


settings = Settings()
