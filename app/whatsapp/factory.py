"""Factory for obtaining the configured WhatsAppGateway instance."""

import logging

from app.config import settings
from app.whatsapp.base import WhatsAppGateway
from app.whatsapp.evolution import EvolutionGateway, MockWhatsAppGateway

logger = logging.getLogger(__name__)


def get_whatsapp_gateway(force_mock: bool = False) -> WhatsAppGateway:
    """Return the active WhatsAppGateway implementation based on settings.

    In test environments or when no API key is set, returns MockWhatsAppGateway.
    Otherwise, returns EvolutionGateway.
    """
    if force_mock or settings.environment == "test" or not settings.evolution_api_key:
        logger.info("Usando MockWhatsAppGateway (ambiente local/testes).")
        return MockWhatsAppGateway()

    logger.info(
        "Conectando ao EvolutionGateway (URL: %s, Instância: %s).",
        settings.evolution_api_url,
        settings.evolution_instance_name,
    )
    return EvolutionGateway(
        api_url=settings.evolution_api_url,
        api_key=settings.evolution_api_key,
        instance_name=settings.evolution_instance_name,
    )
