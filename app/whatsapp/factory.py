"""Factory for obtaining the configured WhatsAppGateway instance."""

import logging

from app.config import settings
from app.whatsapp.base import WhatsAppGateway
from app.whatsapp.evolution import EvolutionGateway, MockWhatsAppGateway
from app.whatsapp.meta import MetaCloudGateway

logger = logging.getLogger(__name__)


def get_whatsapp_gateway(force_mock: bool = False) -> WhatsAppGateway:
    """Return the active WhatsAppGateway implementation based on settings.

    Resolution order:
    - If `force_mock`, `ENVIRONMENT=test`, or `WHATSAPP_PROVIDER=mock`: MockWhatsAppGateway.
    - If `WHATSAPP_PROVIDER=meta` (or `auto` with Meta credentials set): MetaCloudGateway.
    - If `WHATSAPP_PROVIDER=evolution` (or `auto` with Evolution key set): EvolutionGateway.
    - Fallback: MockWhatsAppGateway.
    """
    provider = settings.whatsapp_provider
    if force_mock or settings.environment == "test" or provider == "mock":
        logger.info("Usando MockWhatsAppGateway (ambiente local/testes).")
        return MockWhatsAppGateway()

    has_meta = bool(settings.meta_access_token and settings.meta_phone_number_id)
    has_evolution = bool(settings.evolution_api_key)

    if provider == "meta" or (provider == "auto" and has_meta):
        if has_meta:
            logger.info(
                "Conectando ao MetaCloudGateway (Phone Number ID: %s, API: %s).",
                settings.meta_phone_number_id,
                settings.meta_api_version,
            )
            return MetaCloudGateway(
                access_token=settings.meta_access_token,
                phone_number_id=settings.meta_phone_number_id,
                api_version=settings.meta_api_version,
            )
        logger.warning(
            "WHATSAPP_PROVIDER='meta' configurado, mas META_ACCESS_TOKEN ou META_PHONE_NUMBER_ID ausentes. "
            "Usando MockWhatsAppGateway."
        )
        return MockWhatsAppGateway()

    if provider in {"auto", "evolution"} and has_evolution:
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

    logger.info("Nenhuma credencial real de WhatsApp configurada; usando MockWhatsAppGateway.")
    return MockWhatsAppGateway()
