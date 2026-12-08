"""Clinic configuration models and YAML loader."""

import logging
import re
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from app.config import BASE_DIR, settings

logger = logging.getLogger(__name__)
CLIENTS_DIR = BASE_DIR / "clients"
VALID_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class ServiceItem(BaseModel):
    """Represents a clinic service or procedure."""

    name: str = Field(description="Name of the service")
    description: str = Field(description="Short description of the service")
    price: float | None = Field(
        default=None,
        description="Price in BRL. If null/None, price is upon evaluation.",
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
    payment_methods: list[str] = Field(default_factory=list)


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
