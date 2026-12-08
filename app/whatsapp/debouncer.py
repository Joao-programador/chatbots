"""Message debouncer aggregating rapid bursts of user messages into a single turn."""

import asyncio
import logging
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

# Type for the async callback executed when the debounce window expires:
# on_flush(sender_phone, concatenated_text, last_external_message_id) -> None
FlushCallback = Callable[[str, str, str | None], Awaitable[None]]


class MessageDebouncer:
    """Buffers consecutive messages from the same sender within a time window into a single prompt."""

    def __init__(self, delay_seconds: float = 2.0):
        self.delay_seconds = delay_seconds
        self._buffers: dict[str, list[str]] = {}
        self._last_msg_ids: dict[str, str | None] = {}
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
        """Add a text message to the sender's buffer and reset the debounce timer.

        If immediate=True, flushes the buffer immediately without waiting.
        """
        key = buffer_key or sender_phone
        async with self._lock:
            if key not in self._buffers:
                self._buffers[key] = []

            self._buffers[key].append(text)
            self._last_msg_ids[key] = external_message_id

            # Cancel previous pending timer for this sender/clinic key
            if key in self._tasks and not self._tasks[key].done():
                self._tasks[key].cancel()

            if immediate or self.delay_seconds <= 0:
                await self._flush_unlocked(key, sender_phone, on_flush)
            else:
                self._tasks[key] = asyncio.create_task(
                    self._wait_and_flush(key, sender_phone, on_flush)
                )

    async def _wait_and_flush(
        self,
        key: str,
        sender_phone: str,
        on_flush: FlushCallback | None,
    ) -> None:
        """Wait for delay_seconds and then flush the buffer."""
        try:
            await asyncio.sleep(self.delay_seconds)
            async with self._lock:
                await self._flush_unlocked(key, sender_phone, on_flush)
        except asyncio.CancelledError:
            # Expected when a newer message arrived in the same window
            pass

    async def _flush_unlocked(
        self,
        key: str,
        sender_phone: str,
        on_flush: FlushCallback | None,
    ) -> None:
        """Flush and clear the buffered messages for a key (caller must hold lock)."""
        messages = self._buffers.pop(key, [])
        last_id = self._last_msg_ids.pop(key, None)
        self._tasks.pop(key, None)

        if not messages or not on_flush:
            return

        concatenated_text = "\n".join(messages).strip()
        if not concatenated_text:
            return

        try:
            await on_flush(sender_phone, concatenated_text, last_id)
        except Exception as e:
            logger.error("Erro ao processar mensagens debounced para %s: %s", sender_phone, e)
