"""
Rate Limiter em memória para proteção contra spam e abuso de mensagens no WhatsApp.

Implementa o algoritmo de janela deslizante (Sliding Window) para limitar a quantidade
de mensagens processadas por número de telefone em um intervalo de tempo configurável,
protegendo a agência contra consumo excessivo de tokens do LLM e loops de mensagens.
"""

from __future__ import annotations

import math
import threading
import time
from typing import Optional


class InMemoryRateLimiter:
    """Thread-safe sliding-window rate limiter keyed by sender identifier."""

    def __init__(
        self,
        max_requests: int = 10,
        window_seconds: int = 60,
        max_tracked_keys: int = 10_000,
    ) -> None:
        """
        Inicializa o limitador.

        Args:
            max_requests: Número máximo de requisições permitidas na janela.
            window_seconds: Tamanho da janela em segundos (padrão: 60s).
            max_tracked_keys: Teto de chaves simultâneas em memória para evitar crescimento ilimitado.
        """
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_tracked_keys = max(max_tracked_keys, 1)
        self._requests: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _evict_stale_keys(self, window_start: float) -> None:
        """Remove chaves com janela expirada e aplica teto máximo de memória."""
        stale_keys = [
            key for key, timestamps in self._requests.items()
            if not timestamps or timestamps[-1] <= window_start
        ]
        for key in stale_keys:
            self._requests.pop(key, None)

        while len(self._requests) >= self.max_tracked_keys:
            oldest_key = next(iter(self._requests))
            self._requests.pop(oldest_key, None)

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

        with self._lock:
            if identifier not in self._requests and len(self._requests) >= self.max_tracked_keys:
                self._evict_stale_keys(window_start)
            elif len(self._requests) > 0 and len(self._requests) % 500 == 0:
                stale = [k for k, ts in self._requests.items() if not ts or ts[-1] <= window_start]
                for k in stale:
                    self._requests.pop(k, None)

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
        with self._lock:
            if identifier:
                self._requests.pop(identifier, None)
            else:
                self._requests.clear()
