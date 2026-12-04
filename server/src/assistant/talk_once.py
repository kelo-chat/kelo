"""The app's own id for a message it sends (TalkIn.client_message_id): the same id never makes a second message or a second turn.

The id is kept in the message's own row (messages.once_key = "talk:" + id): the unique index on once_key is the whole idempotency, there
is no time window and nothing to clean up (the key goes with its message when the chat is cleared). `TalkOnce` only closes the gap before
the row exists: the secret judge is awaited before the insert, so a resend can arrive while the first POST still runs; a lock per id makes
the second one wait and then find the first message. Memory is the sends in flight only."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator

PREFIX = "talk:"


class TalkOnce:
    def __init__(self) -> None:
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}   # id -> (its lock, the sends holding or waiting for it)

    @staticmethod
    def key(client_id: str) -> str:
        return PREFIX + client_id

    def pending(self, client_id: str) -> bool:
        """A POST with this id is being handled now."""
        return client_id in self._locks

    @asynccontextmanager
    async def hold(self, client_id: str) -> AsyncIterator[None]:
        lock, n = self._locks.get(client_id) or (asyncio.Lock(), 0)
        self._locks[client_id] = (lock, n + 1)
        try:
            async with lock:
                yield
        finally:
            lock2, n2 = self._locks[client_id]
            if n2 <= 1:
                del self._locks[client_id]
            else:
                self._locks[client_id] = (lock2, n2 - 1)
