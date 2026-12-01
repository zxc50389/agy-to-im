"""Tests for the pure helpers in src.telegram."""
from __future__ import annotations

import pytest

from src.config import TelegramConfig
from src.telegram import (
    InboundMessage,
    chunk_message,
    is_authorized,
    is_bot_addressed,
    is_group_chat,
    parse_update,
    strip_bot_mention,
)


# --- parse_update ----------------------------------------------------

def _msg(text: str = "hi", user_id: int = 99999999, chat_id: int = 99999999) -> dict:
    return {
        "update_id": 100,
        "message": {
            "message_id": 1,
            "date": 0,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
            "text": text,
        },
    }


def test_parse_update_extracts_text() -> None:
    msg = parse_update(_msg(text="hello kimi"))
    assert msg == InboundMessage(
        update_id=100, chat_id=99999999, user_id=99999999, text="hello kimi"
    )


def test_parse_update_returns_none_when_no_message() -> None:
    assert parse_update({"update_id": 100}) is None


def test_parse_update_returns_message_for_photo() -> None:
    upd = _msg()
    del upd["message"]["text"]
    upd["message"]["photo"] = [{"file_id": "abc"}]
    result = parse_update(upd)
    assert result is not None
    assert result.photo == [{"file_id": "abc"}]


def test_parse_update_returns_none_for_edited_message() -> None:
    upd = _msg()
    upd["edited_message"] = upd.pop("message")
    assert parse_update(upd) is None


# --- is_authorized ---------------------------------------------------

def _cfg(user_ids: list[int], chat_ids: list[int] | None = None) -> TelegramConfig:
    return TelegramConfig(
        bot_token="x",
        allowed_user_ids=user_ids,
        allowed_chat_ids=chat_ids or [],
    )


def test_is_authorized_allows_listed_user() -> None:
    msg = InboundMessage(update_id=1, chat_id=10, user_id=42, text="hi")
    assert is_authorized(msg, _cfg([42])) is True


def test_is_authorized_blocks_unlisted_user() -> None:
    msg = InboundMessage(update_id=1, chat_id=10, user_id=999, text="hi")
    assert is_authorized(msg, _cfg([42])) is False


def test_is_authorized_with_chat_whitelist_blocks_other_chats() -> None:
    msg = InboundMessage(update_id=1, chat_id=20, user_id=42, text="hi")
    assert is_authorized(msg, _cfg([42], chat_ids=[10])) is False


def test_is_authorized_with_chat_whitelist_allows_listed_chat() -> None:
    msg = InboundMessage(update_id=1, chat_id=10, user_id=42, text="hi")
    assert is_authorized(msg, _cfg([42], chat_ids=[10])) is True


# --- chunk_message ---------------------------------------------------

def test_chunk_short_message_returned_as_single_chunk() -> None:
    assert chunk_message("hello", max_len=4096) == ["hello"]


def test_chunk_empty_message_returned_as_empty_list() -> None:
    assert chunk_message("", max_len=4096) == []


def test_chunk_long_message_splits_on_newlines() -> None:
    body = ("line\n" * 1000).rstrip("\n")
    chunks = chunk_message(body, max_len=100)
    assert all(len(c) <= 100 for c in chunks)
    assert "".join(c if c.endswith("\n") else c + "\n" for c in chunks).rstrip("\n") == body


def test_chunk_long_unbroken_text_hard_splits() -> None:
    body = "a" * 9000
    chunks = chunk_message(body, max_len=4096)
    assert all(len(c) <= 4096 for c in chunks)
    assert "".join(chunks) == body


def test_chunk_default_max_is_4096() -> None:
    body = "x" * 5000
    chunks = chunk_message(body)
    assert all(len(c) <= 4096 for c in chunks)


# --- group mention / reply / authorization ---------------------------

def test_parse_update_extracts_group_mentions_with_utf16_emoji_and_reply() -> None:
    # '😀' is 2 UTF-16 code units, space is 1 -> '@my_bot' starts at UTF-16 offset 3, length 7
    upd = {
        "update_id": 201,
        "message": {
            "message_id": 55,
            "date": 0,
            "chat": {"id": -100123456, "type": "supergroup"},
            "from": {"id": 777, "is_bot": False, "first_name": "Bob"},
            "text": "😀 @my_bot draw a cat",
            "entities": [{"offset": 3, "length": 7, "type": "mention"}],
            "reply_to_message": {
                "message_id": 50,
                "from": {"id": 999, "is_bot": True, "username": "my_bot"},
            },
        },
    }
    msg = parse_update(upd)
    assert msg is not None
    assert msg.chat_type == "supergroup"
    assert msg.mentions == ("my_bot",)
    assert msg.reply_to_user_id == 999
    assert msg.reply_to_username == "my_bot"
    assert msg.reply_to_is_bot is True
    assert msg.message_id == 55
    assert msg.sender_name == "Bob"
    assert is_group_chat(msg.chat_type, msg.chat_id) is True


def test_parse_update_sanitizes_sender_name() -> None:
    upd = {
        "update_id": 202,
        "message": {
            "message_id": 56,
            "date": 0,
            "chat": {"id": -100123, "type": "supergroup"},
            "from": {
                "id": 777,
                "is_bot": False,
                "first_name": "Alice\n[Admin]",
                "username": "alice_tw",
            },
            "text": "hello",
        },
    }
    msg = parse_update(upd)
    assert msg is not None
    assert msg.sender_name == "Alice Admin (@alice_tw)"


def test_parse_update_extracts_replied_photo_and_document() -> None:
    upd = {
        "update_id": 203,
        "message": {
            "message_id": 57,
            "date": 0,
            "chat": {"id": -100123, "type": "supergroup"},
            "from": {"id": 777, "is_bot": False, "first_name": "Bob"},
            "text": "@bot edit this photo",
            "reply_to_message": {
                "message_id": 40,
                "from": {"id": 888, "is_bot": False, "first_name": "Alice"},
                "photo": [{"file_id": "p_small", "file_size": 100}, {"file_id": "p_big", "file_size": 5000}],
                "document": {"file_id": "d1", "file_name": "ref.png", "mime_type": "image/png", "file_size": 2000},
            },
        },
    }
    msg = parse_update(upd)
    assert msg is not None
    assert msg.reply_photo is not None and len(msg.reply_photo) == 2
    assert msg.reply_document is not None and msg.reply_document["file_id"] == "d1"


def test_is_bot_addressed_and_strip_mention() -> None:
    m_mention = InboundMessage(
        update_id=1, chat_id=-1001, user_id=7, text="@MyBot draw a cat", chat_type="supergroup", mentions=("mybot",)
    )
    m_cmd = InboundMessage(
        update_id=2, chat_id=-1001, user_id=7, text="/usage@mybot", chat_type="supergroup", mentions=("mybot",)
    )
    m_other_cmd = InboundMessage(
        update_id=3, chat_id=-1001, user_id=7, text="/usage@otherbot", chat_type="supergroup", mentions=("otherbot",)
    )
    m_plain = InboundMessage(
        update_id=4, chat_id=-1001, user_id=7, text="good morning everyone", chat_type="supergroup"
    )
    m_reply_no_mention = InboundMessage(
        update_id=5, chat_id=-1001, user_id=7, text="make it watercolor", chat_type="supergroup",
        reply_to_user_id=999, reply_to_username="MyBot", reply_to_is_bot=True,
    )
    m_reply_with_mention = InboundMessage(
        update_id=6, chat_id=-1001, user_id=7, text="@MyBot make it watercolor", chat_type="supergroup",
        mentions=("mybot",), reply_to_user_id=999, reply_to_username="MyBot", reply_to_is_bot=True,
    )
    assert is_bot_addressed(m_mention, bot_username="@mybot", bot_id=999) is True
    assert is_bot_addressed(m_cmd, bot_username="@mybot", bot_id=999) is True
    assert is_bot_addressed(m_other_cmd, bot_username="@mybot", bot_id=999) is False
    assert is_bot_addressed(m_plain, bot_username="@mybot", bot_id=999) is False
    assert is_bot_addressed(m_reply_no_mention, bot_username="@mybot", bot_id=999) is False
    assert is_bot_addressed(m_reply_with_mention, bot_username="@mybot", bot_id=999) is True

    assert strip_bot_mention("@MyBot draw a cat", "@mybot") == "draw a cat"
    assert strip_bot_mention("draw a cat @mybot", "@mybot") == "draw a cat"
    assert strip_bot_mention("/usage@mybot", "@mybot") == "/usage"
    assert strip_bot_mention("@mybot /id", "@mybot") == "/id"
    assert strip_bot_mention("@mybot", "@mybot") == ""


def test_is_authorized_group_allow_all_members_preserves_private_dm() -> None:
    cfg = TelegramConfig(
        bot_token="x",
        allowed_user_ids=[42],
        allowed_chat_ids=[-100123],
        group_require_mention=True,
        group_allow_all_members=True,
    )
    # Any member in whitelisted group is allowed
    assert is_authorized(InboundMessage(1, -100123, 888, "hi", chat_type="supergroup"), cfg) is True
    # Non-whitelisted group is denied even for owner
    assert is_authorized(InboundMessage(2, -100999, 42, "hi", chat_type="supergroup"), cfg) is False
    # Owner private DM still works even though allowed_chat_ids only lists a negative group ID
    assert is_authorized(InboundMessage(3, 42, 42, "hi", chat_type="private"), cfg) is True
    # Stranger private DM is still blocked
    assert is_authorized(InboundMessage(4, 888, 888, "hi", chat_type="private"), cfg) is False

    # When allowed_chat_ids is empty, group_allow_all_members stays default-deny for strangers
    cfg_empty = TelegramConfig(
        bot_token="x",
        allowed_user_ids=[42],
        allowed_chat_ids=[],
        group_require_mention=True,
        group_allow_all_members=True,
    )
    assert is_authorized(InboundMessage(5, -100123, 42, "hi", chat_type="supergroup"), cfg_empty) is True
    assert is_authorized(InboundMessage(6, -100123, 888, "hi", chat_type="supergroup"), cfg_empty) is False
