"""Clinic configuration models and YAML loader."""

from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from app.config import settings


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
