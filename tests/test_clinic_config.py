"""Automated tests for clinic configuration loading and validation."""

import pytest
from pydantic import ValidationError

from app.bot.clinic_config import load_clinic_config


def test_load_clinic_config_success():
    """Test loading the active clinic YAML successfully."""
    config = load_clinic_config()

    # Clinic general info
    assert config.clinic.name == "Clínica Sorriso & Estética"
    assert "Av. Paulista" in config.clinic.address
    assert len(config.clinic.payment_methods) >= 1
    assert "Pix" in config.clinic.payment_methods

    # Services validation
    assert len(config.services) >= 2

    # Service with fixed price
    limpeza = next((s for s in config.services if "Limpeza" in s.name), None)
    assert limpeza is not None
    assert limpeza.price == 180.0

    # Service with null price (evaluation needed)
    botox = next((s for s in config.services if "Botox" in s.name), None)
    assert botox is not None
    assert botox.price is None

    # Prohibited topics
    assert len(config.prohibited_topics) >= 1
    assert any("Diagnósticos" in topic for topic in config.prohibited_topics)


def test_load_clinic_config_file_not_found(tmp_path):
    """Test error handling when the YAML file does not exist."""
    fake_path = tmp_path / "nao_existe.yaml"
    with pytest.raises(FileNotFoundError):
        load_clinic_config(fake_path)


def test_load_clinic_config_invalid_structure(tmp_path):
    """Test error handling when YAML does not conform to the expected schema."""
    bad_yaml = tmp_path / "bad_clinic.yaml"
    bad_yaml.write_text("invalid_key: 123\n", encoding="utf-8")

    with pytest.raises(ValidationError):
        load_clinic_config(bad_yaml)
