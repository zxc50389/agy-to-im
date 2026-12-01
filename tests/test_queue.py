"""Unit tests for src.queue — TurnQueue concurrency and depth enforcement."""
from __future__ import annotations

from src.queue import TurnQueue
from src.telegram import InboundMessage


def _msg(chat_id: int, text: str) -> InboundMessage:
    return InboundMessage(update_id=1, chat_id=chat_id, user_id=chat_id, text=text)


async def test_owner_bypass_marks_queue_active() -> None:
    q = TurnQueue(owner_chat_id=1, max_depth=3)
    assert await q.submit(_msg(1, "owner")) is None
    assert q.active is True
    status = await q.submit(_msg(2, "guest"))
    assert status is not None and "Queued" in status


async def test_duplicate_chat_replaces_pending_without_bypassing() -> None:
    q = TurnQueue(owner_chat_id=1, max_depth=3)
    assert await q.submit(_msg(2, "first")) is None
    assert await q.submit(_msg(3, "queued-1")) is not None
    status = await q.submit(_msg(3, "queued-2"))
    assert status is not None and "Updated queued message" in status
    assert len(q.pending) == 1
    assert q.pending[0][1].text == "queued-2"


async def test_queue_respects_configured_max_depth() -> None:
    q = TurnQueue(owner_chat_id=1, max_depth=2)
    assert await q.submit(_msg(10, "active")) is None
    assert await q.submit(_msg(11, "p1")) is not None
    assert await q.submit(_msg(12, "p2")) is not None
    full = await q.submit(_msg(13, "p3"))
    assert full is not None and "Queue full" in full


async def test_group_members_do_not_overwrite_each_other_in_queue() -> None:
    q = TurnQueue(owner_chat_id=1, max_depth=5)
    m_active = InboundMessage(update_id=1, chat_id=-1001, user_id=10, text="active", chat_type="supergroup")
    m_bob1 = InboundMessage(update_id=2, chat_id=-1001, user_id=20, text="bob-1", chat_type="supergroup")
    m_charlie = InboundMessage(update_id=3, chat_id=-1001, user_id=30, text="charlie", chat_type="supergroup")
    m_bob2 = InboundMessage(update_id=4, chat_id=-1001, user_id=20, text="bob-2", chat_type="supergroup")

    assert await q.submit(m_active) is None
    assert "position #1" in (await q.submit(m_bob1) or "")
    assert "position #2" in (await q.submit(m_charlie) or "")
    assert "Updated queued message (position #1)" in (await q.submit(m_bob2) or "")
    assert len(q.pending) == 2
    assert [m.text for _, m, _ in q.pending] == ["bob-2", "charlie"]


async def test_queue_status_redacts_other_chats() -> None:
    q = TurnQueue(owner_chat_id=1, max_depth=5)
    assert await q.submit(_msg(10, "active")) is None
    await q.submit(_msg(42, "secret private dm"))
    await q.submit(_msg(-1001, "group question"))

    group_view = "\n".join(q.status(chat_id=-1001))
    assert "group question" in group_view
    assert "secret private dm" not in group_view
    assert "chat=42" not in group_view
    assert "[other chat]" in group_view
