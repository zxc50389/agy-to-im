"""Turn queue — FIFO async queue for multi-user concurrency."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.config import QueueConfig
    from src.telegram import InboundMessage

LOG = logging.getLogger("antigravity_telegram_bridge")
MAX_QUEUE_DEPTH = 5


class RateLimit:
    __slots__ = ("timestamps",)
    def __init__(self):
        self.timestamps: deque[float] = deque()


@dataclass
class TurnQueue:
    """FIFO queue ensuring one agy turn at a time across all chats.

    When a turn is active, subsequent messages are enqueued.
    Each chat may have at most one pending message.
    Owner gets priority placement at the head of the queue without running
    concurrently over an active turn.
    """
    active: bool = False
    pending: list[tuple[int, "InboundMessage", asyncio.Future[str | None]]] = field(default_factory=list)
    owner_chat_id: int = 0
    owner_user_id: int = 0
    # Rate limit state
    _limits: dict[int, RateLimit] = field(default_factory=dict)
    max_depth: int = MAX_QUEUE_DEPTH
    max_per_user: int = 5
    cooldown_seconds: int = 2

    def reset(
        self,
        *,
        owner_chat_id: int = 0,
        owner_user_id: int = 0,
        max_depth: int = MAX_QUEUE_DEPTH,
        max_per_user: int = 5,
        cooldown_seconds: int = 2,
    ) -> None:
        self.active = False
        self.pending.clear()
        self._limits.clear()
        self.owner_chat_id = owner_chat_id
        self.owner_user_id = owner_user_id
        self.max_depth = max_depth
        self.max_per_user = max_per_user
        self.cooldown_seconds = cooldown_seconds

    def _is_owner(self, msg: "InboundMessage") -> bool:
        if self.owner_user_id and msg.user_id == self.owner_user_id:
            return True
        return bool(self.owner_chat_id and msg.chat_id == self.owner_chat_id)

    def _pos(self, chat_id: int) -> int:
        for i, (cid, _, _) in enumerate(self.pending):
            if cid == chat_id:
                return i + 1
        return len(self.pending) + 1

    def _already_queued(self, chat_id: int) -> bool:
        return any(cid == chat_id for cid, _, _ in self.pending)

    def check_ratelimit(self, user_id: int) -> tuple[bool, int]:
        """Returns (allowed, wait_seconds). Sliding window per user."""
        now = time.monotonic()
        rl = self._limits.setdefault(user_id, RateLimit())
        window = max(1, self.cooldown_seconds)
        while rl.timestamps and rl.timestamps[0] < now - window:
            rl.timestamps.popleft()
        if len(rl.timestamps) >= self.max_per_user:
            wait = int(rl.timestamps[0] + window - now) + 1
            return False, max(wait, 1)
        rl.timestamps.append(now)
        return True, 0

    async def submit(self, msg: "InboundMessage") -> str | None:
        """Submit a message for processing. Returns queued status str or None to proceed.

        Returns None when the caller should execute immediately.
        Returns a str when the message was enqueued (status for user).
        """
        cid = msg.chat_id
        is_owner = self._is_owner(msg)

        # Already active — enqueue (never run concurrently on top of an active turn)
        if self.active:
            for i, (queued_cid, queued_msg, fut) in enumerate(self.pending):
                if queued_cid == cid and queued_msg.user_id == msg.user_id:
                    self.pending[i] = (cid, msg, fut)
                    return f"⏳ Updated queued message (position #{i + 1})."
            if is_owner:
                fut: asyncio.Future[str | None] = asyncio.Future()
                self.pending.insert(0, (cid, msg, fut))
                return "⏳ Priority queued (position #1). Processing next…"
            if len(self.pending) >= self.max_depth:
                return "🚫 Queue full. Try again shortly."
            fut = asyncio.Future()
            self.pending.append((cid, msg, fut))
            return f"⏳ Queued (position #{len(self.pending)}). Processing soon…"

        # Not active — proceed
        self.active = True
        return None

    def complete(self) -> None:
        """Mark current turn as complete."""
        self.active = False

    def next(self) -> tuple["InboundMessage", asyncio.Future[str | None]] | None:
        """Return next queued message or None."""
        if not self.pending:
            return None
        _, msg, fut = self.pending.pop(0)
        self.active = True
        return msg, fut

    def status(self, *, chat_id: int | None = None) -> list[str]:
        lines = [f"Active: {'yes' if self.active else 'no'}"]
        if self.pending:
            lines.append(f"Queue ({len(self.pending)}):")
            for i, (cid, msg, _) in enumerate(self.pending):
                if chat_id is not None and cid != chat_id:
                    lines.append(f"  #{i+1} [other chat]")
                    continue
                preview = msg.text[:40] + ("…" if len(msg.text) > 40 else "")
                lines.append(f"  #{i+1} chat={cid} \"{preview}\"")
        else:
            lines.append("Queue: empty")
        return lines
