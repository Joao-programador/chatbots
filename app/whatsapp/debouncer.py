"""Message debouncer aggregating rapid bursts of user messages into a single turn."""

import asyncio
import logging
from collections import deque
from typing import Awaitable, Callable

from app.services.lead_service import mask_phone

logger = logging.getLogger(__name__)

# Type for the async callback executed when the debounce window expires:
# on_flush(sender_phone, concatenated_text, last_external_message_id) -> None
FlushCallback = Callable[[str, str, str | None], Awaitable[None]]

MAX_BUFFERED_MESSAGES_PER_KEY = 50
MAX_DEBOUNCE_KEYS = 5_000
MAX_BATCH_CHARS = 4_000


class MessageDebouncer:
    """Buffers consecutive messages from the same sender within a time window into a single prompt."""

    def __init__(self, delay_seconds: float = 2.0):
        self.delay_seconds = delay_seconds
        self._buffers: dict[str, list[str]] = {}
        self._buffer_chars: dict[str, int] = {}
        self._msg_ids: dict[str, list[str]] = {}
        self._recent_flushed_ids: deque[str] = deque(maxlen=2_000)
        self._tasks: dict[str, asyncio.Task] = {}
        self._lock = asyncio.Lock()

    async def add_message(
        self,
        sender_phone: str,
        text: str,
        external_message_id: str | None = None,
        on_flush: FlushCallback | None = None,
        immediate: bool = False,
        buffer_key: str | None = None,
    ) -> None:
        """Add a text message to the sender's buffer and reset the debounce timer."""
        key = buffer_key or sender_phone
        flush_payload: tuple[str, str | None] | None = None

        async with self._lock:
            if external_message_id and (
                external_message_id in self._recent_flushed_ids
                or external_message_id in self._msg_ids.get(key, [])
            ):
                return

            if key not in self._buffers:
                if len(self._buffers) >= MAX_DEBOUNCE_KEYS:
                    oldest_key = next(iter(self._buffers))
                    self._buffers.pop(oldest_key, None)
                    self._buffer_chars.pop(oldest_key, None)
                    self._msg_ids.pop(oldest_key, None)
                    old_task = self._tasks.pop(oldest_key, None)
                    if old_task and not old_task.done():
                        old_task.cancel()
                self._buffers[key] = []
                self._buffer_chars[key] = 0
                self._msg_ids[key] = []

            current_chars = self._buffer_chars[key]
            if len(self._buffers[key]) < MAX_BUFFERED_MESSAGES_PER_KEY and current_chars < MAX_BATCH_CHARS:
                remaining = MAX_BATCH_CHARS - current_chars
                snippet = text[:remaining]
                self._buffers[key].append(snippet)
                self._buffer_chars[key] = current_chars + len(snippet)

            if external_message_id and external_message_id not in self._msg_ids[key]:
                self._msg_ids[key].append(external_message_id)

            # Cancel previous pending timer for this sender/clinic key
            if key in self._tasks and not self._tasks[key].done():
                self._tasks[key].cancel()

            if immediate or self.delay_seconds <= 0:
                flush_payload = self._pop_flush_payload_unlocked(key)
            else:
                self._tasks[key] = asyncio.create_task(
                    self._wait_and_flush(key, sender_phone, on_flush)
                )

        if flush_payload is not None:
            concatenated_text, last_id = flush_payload
            await self._execute_flush(sender_phone, concatenated_text, last_id, on_flush)

    async def _wait_and_flush(
        self,
        key: str,
        sender_phone: str,
        on_flush: FlushCallback | None,
    ) -> None:
        """Wait for delay_seconds, pop buffered payload under lock, then invoke on_flush outside lock."""
        try:
            await asyncio.sleep(self.delay_seconds)
            async with self._lock:
                flush_payload = self._pop_flush_payload_unlocked(key)
        except asyncio.CancelledError:
            return

        if flush_payload is not None:
            concatenated_text, last_id = flush_payload
            await self._execute_flush(sender_phone, concatenated_text, last_id, on_flush)

    def _pop_flush_payload_unlocked(self, key: str) -> tuple[str, str | None] | None:
        """Extract and clear buffered state for a key (caller must hold self._lock)."""
        messages = self._buffers.pop(key, [])
        self._buffer_chars.pop(key, None)
        msg_ids = self._msg_ids.pop(key, [])
        self._tasks.pop(key, None)

        for msg_id in msg_ids:
            self._recent_flushed_ids.append(msg_id)

        if not messages:
            return None

        concatenated_text = "\n".join(messages).strip()
        if not concatenated_text:
            return None

        last_id = msg_ids[-1] if msg_ids else None
        return concatenated_text, last_id

    async def _execute_flush(
        self,
        sender_phone: str,
        concatenated_text: str,
        last_id: str | None,
        on_flush: FlushCallback | None,
    ) -> None:
        """Run on_flush outside self._lock so concurrent clinics/phones are never blocked."""
        if not on_flush:
            return
        try:
            await on_flush(sender_phone, concatenated_text, last_id)
        except Exception as e:
            logger.error("Erro ao processar mensagens debounced para %s: %s", mask_phone(sender_phone), e)
