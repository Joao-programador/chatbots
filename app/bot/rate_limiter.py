"""
Rate Limiter em memória para proteção contra spam e abuso de mensagens no WhatsApp.

Implementa o algoritmo de janela deslizante (Sliding Window) para limitar a quantidade
de mensagens processadas por número de telefone em um intervalo de tempo configurável,
protegendo a agência contra consumo excessivo de tokens do LLM e loops de mensagens.
"""

from __future__ import annotations

import math
import time
from typing import Optional


class InMemoryRateLimiter:
    """Controlador de taxa de requisições por identificador (ex: número de telefone)."""

    def __init__(self, max_requests: int = 10, window_seconds: int = 60) -> None:
        """
        Inicializa o limitador.

        Args:
            max_requests: Número máximo de requisições permitidas na janela.
            window_seconds: Tamanho da janela em segundos (padrão: 60s).
        """
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._requests: dict[str, list[float]] = {}

    def is_allowed(self, identifier: str) -> tuple[bool, int]:
        """
        Verifica se a requisição do identificador é permitida e registra o timestamp.

        Args:
            identifier: Chave única do emissor (ex: número de telefone normalizado).

        Returns:
            Tupla (permitido: bool, segundos_restantes_para_tentar_novamente: int).
            Se permitido for True, o segundo valor é 0.
        """
        if not identifier:
            return True, 0

        now = time.time()
        window_start = now - self.window_seconds

        timestamps = self._requests.get(identifier, [])
        # Remove registros fora da janela deslizante atual
        valid_timestamps = [ts for ts in timestamps if ts > window_start]

        if len(valid_timestamps) >= self.max_requests:
            earliest_timestamp = valid_timestamps[0]
            retry_after = int(math.ceil(earliest_timestamp + self.window_seconds - now))
            self._requests[identifier] = valid_timestamps
            return False, max(retry_after, 1)

        valid_timestamps.append(now)
        self._requests[identifier] = valid_timestamps
        return True, 0

    def get_rate_limit_message(self, retry_after: int) -> str:
        """Gera mensagem amigável para informar o paciente sobre a pausa temporária."""
        return (
            f"Você enviou várias mensagens em um curto intervalo. Para garantir a qualidade "
            f"do nosso atendimento, por favor aguarde cerca de {retry_after} segundos "
            f"antes de enviar a próxima mensagem. Agradecemos a compreensão!"
        )

    def reset(self, identifier: Optional[str] = None) -> None:
        """Limpa o histórico de requisições (útil para testes ou desbloqueio manual)."""
        if identifier:
            self._requests.pop(identifier, None)
        else:
            self._requests.clear()
