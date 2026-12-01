"""Tests for the async TelegramClient HTTP wrapper."""
from __future__ import annotations

import pytest
from pytest_httpx import HTTPXMock

from src.telegram import TelegramClient


pytestmark = pytest.mark.asyncio


async def test_get_updates_long_polls_with_offset_and_timeout(
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOKEN/getUpdates?offset=42&timeout=30&allowed_updates=%5B%22message%22%2C%22callback_query%22%5D",
        method="GET",
        json={"ok": True, "result": [{"update_id": 50}]},
    )
    async with TelegramClient("TOKEN") as tg:
        updates = await tg.get_updates(offset=42, timeout=30)
    assert updates == [{"update_id": 50}]


async def test_get_updates_raises_on_telegram_error(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOKEN/getUpdates?offset=1&timeout=30&allowed_updates=%5B%22message%22%2C%22callback_query%22%5D",
        method="GET",
        json={"ok": False, "description": "Unauthorized"},
        status_code=401,
    )
    async with TelegramClient("TOKEN") as tg:
        with pytest.raises(RuntimeError, match="Unauthorized"):
            await tg.get_updates(offset=1)


async def test_send_message_splits_long_text(httpx_mock: HTTPXMock) -> None:
    body = "x" * 9000
    for _ in range(3):
        httpx_mock.add_response(
            url="https://api.telegram.org/botTOKEN/sendMessage",
            method="POST",
            json={"ok": True, "result": {}},
        )
    async with TelegramClient("TOKEN") as tg:
        await tg.send_message(chat_id=10, text=body)
    requests = httpx_mock.get_requests()
    assert len(requests) == 3
    for r in requests:
        assert r.method == "POST"
        assert r.url.path == "/botTOKEN/sendMessage"


async def test_send_message_skips_empty_text(httpx_mock: HTTPXMock) -> None:
    async with TelegramClient("TOKEN") as tg:
        await tg.send_message(chat_id=10, text="")
    assert httpx_mock.get_requests() == []


async def test_send_chat_action_posts_typing(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOKEN/sendChatAction",
        method="POST",
        json={"ok": True, "result": True},
    )
    async with TelegramClient("TOKEN") as tg:
        await tg.send_chat_action(chat_id=10, action="typing")
    req = httpx_mock.get_requests()[0]
    assert req.method == "POST"
    body = req.read().decode()
    assert "typing" in body
    assert "10" in body


async def test_set_my_commands_posts_commands_and_scope(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOKEN/setMyCommands",
        method="POST",
        json={"ok": True, "result": True},
    )
    async with TelegramClient("TOKEN") as tg:
        await tg.set_my_commands(
            [{"command": "model", "description": "Pick a model"}],
            scope={"type": "all_private_chats"},
        )
    req = httpx_mock.get_requests()[0]
    assert req.method == "POST"
    body = req.read().decode()
    assert "model" in body
    assert "all_private_chats" in body


async def test_send_and_edit_message_pass_parse_mode(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOKEN/sendMessage",
        method="POST",
        json={"ok": True, "result": {"message_id": 99}},
    )
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOKEN/editMessageText",
        method="POST",
        json={"ok": True, "result": True},
    )
    async with TelegramClient("TOKEN") as tg:
        mid = await tg.send_message(chat_id=10, text="<b>Hi</b>", parse_mode="HTML")
        assert mid == 99
        await tg.edit_message_text(chat_id=10, message_id=99, text="<b>Updated</b>", parse_mode="HTML")
    reqs = httpx_mock.get_requests()
    assert '"parse_mode":"HTML"' in reqs[0].read().decode().replace(" ", "")
    assert '"parse_mode":"HTML"' in reqs[1].read().decode().replace(" ", "")


async def test_send_photo_uploads_multipart(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOKEN/sendPhoto",
        method="POST",
        json={"ok": True, "result": {"message_id": 123}},
    )
    async with TelegramClient("TOKEN") as tg:
        mid = await tg.send_photo(chat_id=10, photo=b"\x89PNG\r\n", filename="cat.png", caption="meow")
    assert mid == 123
    req = httpx_mock.get_requests()[0]
    assert req.method == "POST"
    assert req.url.path == "/botTOKEN/sendPhoto"
    body = req.read()
    assert b'name="chat_id"' in body
    assert b"cat.png" in body
    assert b"meow" in body
    assert b"\x89PNG\r\n" in body


async def test_send_document_uploads_multipart(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOKEN/sendDocument",
        method="POST",
        json={"ok": True, "result": {"message_id": 124}},
    )
    async with TelegramClient("TOKEN") as tg:
        mid = await tg.send_document(chat_id=10, document=b"GIF89a", filename="anim.gif")
    assert mid == 124
    req = httpx_mock.get_requests()[0]
    assert req.url.path == "/botTOKEN/sendDocument"
    body = req.read()
    assert b"anim.gif" in body
    assert b"GIF89a" in body


async def test_send_photo_raises_on_telegram_error(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOKEN/sendPhoto",
        method="POST",
        json={"ok": False, "description": "Bad Request: PHOTO_INVALID_DIMENSIONS"},
        status_code=400,
    )
    async with TelegramClient("TOKEN") as tg:
        with pytest.raises(RuntimeError, match="PHOTO_INVALID_DIMENSIONS"):
            await tg.send_photo(chat_id=10, photo=b"\x89PNG", filename="bad.png")


async def test_send_message_and_photo_include_reply_to_message_id(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOKEN/sendMessage",
        method="POST",
        json={"ok": True, "result": {"message_id": 201}},
    )
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOKEN/sendPhoto",
        method="POST",
        json={"ok": True, "result": {"message_id": 202}},
    )
    async with TelegramClient("TOKEN") as tg:
        await tg.send_message(chat_id=-1001, text="hello", reply_to_message_id=55)
        await tg.send_photo(chat_id=-1001, photo=b"\x89PNG", filename="x.png", reply_to_message_id=55)
    reqs = httpx_mock.get_requests()
    assert '"reply_to_message_id":55' in reqs[0].read().decode().replace(" ", "")
    photo_body = reqs[1].read()
    assert b'name="reply_to_message_id"' in photo_body
    assert b"55" in photo_body
