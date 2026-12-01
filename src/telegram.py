"""Telegram glue: pure helpers + async HTTP client with media + webhook support."""
from __future__ import annotations

from dataclasses import dataclass, field
import mimetypes
import re
from typing import Any

from src.config import TelegramConfig


@dataclass(frozen=True)
class InboundMessage:
    update_id: int
    chat_id: int
    user_id: int
    text: str
    photo: list[dict[str, Any]] | None = None
    document: dict[str, Any] | None = None
    chat_type: str = "private"
    mentions: tuple[str, ...] = ()
    reply_to_user_id: int | None = None
    reply_to_username: str = ""
    reply_to_is_bot: bool = False
    message_id: int | None = field(default=None, compare=False)
    sender_name: str = field(default="", compare=False)
    reply_photo: list[dict[str, Any]] | None = field(default=None, compare=False)
    reply_document: dict[str, Any] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class CallbackQuery:
    update_id: int
    callback_query_id: str
    chat_id: int
    user_id: int
    message_id: int
    data: str
    chat_type: str = "private"


# Telegram inline keyboards are nested lists of dicts: list[list[Button]].
InlineKeyboard = list[list[dict[str, Any]]]


def _extract_mentions(text: str, entities: Any) -> tuple[str, ...]:
    """Extract lowercased @usernames from Telegram entities using UTF-16 offsets."""
    if not text or not isinstance(entities, list):
        return ()
    raw_u16 = text.encode("utf-16-le")
    found: list[str] = []
    seen: set[str] = set()
    for ent in entities:
        if not isinstance(ent, dict):
            continue
        etype = ent.get("type")
        if etype not in ("mention", "bot_command"):
            continue
        offset = ent.get("offset")
        length = ent.get("length")
        if (
            not isinstance(offset, int)
            or isinstance(offset, bool)
            or not isinstance(length, int)
            or isinstance(length, bool)
            or offset < 0
            or length <= 0
        ):
            continue
        seg = raw_u16[offset * 2 : (offset + length) * 2].decode("utf-16-le", errors="ignore")
        uname = ""
        if etype == "mention" and seg.startswith("@"):
            uname = seg[1:].strip().lower()
        elif etype == "bot_command" and "@" in seg:
            uname = seg.split("@", 1)[1].strip().lower()
        if uname and uname not in seen:
            seen.add(uname)
            found.append(uname)
    return tuple(found)


def _format_sender_name(sender: dict[str, Any]) -> str:
    """Build a single-line, prompt-safe display name from a Telegram User object."""
    def _clean(val: Any) -> str:
        if not isinstance(val, str):
            return ""
        cleaned = re.sub(r"[\r\n\t\[\]]+", " ", val)
        return re.sub(r"\s+", " ", cleaned).strip()

    first = _clean(sender.get("first_name"))
    last = _clean(sender.get("last_name"))
    username = _clean(sender.get("username")).lstrip("@")
    full = " ".join(p for p in (first, last) if p)
    if full and username:
        res = f"{full} (@{username})"
    elif full:
        res = full
    elif username:
        res = f"@{username}"
    else:
        return ""
    return res[:64].strip()


def parse_update(update: dict[str, Any]) -> InboundMessage | None:
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None
    raw_text = msg.get("text")
    raw_caption = msg.get("caption")
    text = raw_text or raw_caption or ""
    photo = msg.get("photo")
    doc = msg.get("document")
    if not text and photo is None and doc is None:
        return None
    chat = msg.get("chat") or {}
    sender = msg.get("from") or {}
    cid = chat.get("id")
    uid = sender.get("id")
    uid_n = update.get("update_id")
    if not isinstance(cid, int) or not isinstance(uid, int) or not isinstance(uid_n, int):
        return None
    chat_type_raw = chat.get("type")
    chat_type = chat_type_raw if isinstance(chat_type_raw, str) and chat_type_raw else "private"
    entities = msg.get("entities") if raw_text else msg.get("caption_entities")
    mentions = _extract_mentions(text, entities)

    reply_to = msg.get("reply_to_message")
    reply_uid: int | None = None
    reply_uname = ""
    reply_is_bot = False
    reply_photo: list[dict[str, Any]] | None = None
    reply_doc: dict[str, Any] | None = None
    if isinstance(reply_to, dict):
        r_from = reply_to.get("from")
        if isinstance(r_from, dict):
            r_id = r_from.get("id")
            if isinstance(r_id, int) and not isinstance(r_id, bool):
                reply_uid = r_id
            r_u = r_from.get("username")
            if isinstance(r_u, str):
                reply_uname = r_u.lstrip("@").strip()
            reply_is_bot = bool(r_from.get("is_bot"))
        r_photo = reply_to.get("photo")
        if isinstance(r_photo, list):
            reply_photo = list(r_photo)
        r_doc = reply_to.get("document")
        if isinstance(r_doc, dict):
            reply_doc = r_doc

    raw_mid = msg.get("message_id")
    mid = raw_mid if isinstance(raw_mid, int) and not isinstance(raw_mid, bool) else None

    return InboundMessage(
        update_id=uid_n,
        chat_id=cid,
        user_id=uid,
        text=text,
        photo=list(photo) if isinstance(photo, list) else None,
        document=doc if isinstance(doc, dict) else None,
        chat_type=chat_type,
        mentions=mentions,
        reply_to_user_id=reply_uid,
        reply_to_username=reply_uname,
        reply_to_is_bot=reply_is_bot,
        message_id=mid,
        sender_name=_format_sender_name(sender),
        reply_photo=reply_photo,
        reply_document=reply_doc,
    )


def parse_callback_query(update: dict[str, Any]) -> CallbackQuery | None:
    cq = update.get("callback_query")
    if not isinstance(cq, dict):
        return None
    cq_id = cq.get("id")
    sender = cq.get("from") or {}
    user_id = sender.get("id")
    inner_msg = cq.get("message") or {}
    chat = inner_msg.get("chat") or {}
    chat_id = chat.get("id")
    message_id = inner_msg.get("message_id")
    data = cq.get("data")
    update_id = update.get("update_id")
    if (
        not isinstance(cq_id, str)
        or not isinstance(user_id, int)
        or not isinstance(chat_id, int)
        or not isinstance(message_id, int)
        or not isinstance(data, str)
        or not isinstance(update_id, int)
    ):
        return None
    chat_type_raw = chat.get("type")
    chat_type = chat_type_raw if isinstance(chat_type_raw, str) and chat_type_raw else "private"
    return CallbackQuery(
        update_id=update_id,
        callback_query_id=cq_id,
        chat_id=chat_id,
        user_id=user_id,
        message_id=message_id,
        data=data,
        chat_type=chat_type,
    )


def is_group_chat(chat_type: str, chat_id: int = 0) -> bool:
    return chat_type in ("group", "supergroup") or chat_id < 0


def is_authorized_user(user_id: int, cfg: TelegramConfig) -> bool:
    return user_id in cfg.allowed_user_ids


def is_authorized_chat(chat_id: int, cfg: TelegramConfig) -> bool:
    return not cfg.allowed_chat_ids or chat_id in cfg.allowed_chat_ids


def is_authorized(msg: InboundMessage, cfg: TelegramConfig) -> bool:
    if cfg.group_allow_all_members:
        if is_group_chat(msg.chat_type, msg.chat_id):
            if cfg.allowed_chat_ids:
                return msg.chat_id in cfg.allowed_chat_ids
            return is_authorized_user(msg.user_id, cfg)
        # Private chat: owner/allowed users remain permitted even when allowed_chat_ids
        # only lists negative group chat IDs.
        if not is_authorized_user(msg.user_id, cfg):
            return False
        positive_chats = [cid for cid in cfg.allowed_chat_ids if cid > 0]
        return not positive_chats or msg.chat_id in positive_chats
    if not is_authorized_user(msg.user_id, cfg):
        return False
    return is_authorized_chat(msg.chat_id, cfg)


def is_bot_addressed(
    msg: InboundMessage,
    *,
    bot_username: str,
    bot_id: int | None = None,
    allow_reply: bool = False,
) -> bool:
    """Return True if a group message explicitly mentions @bot (or /cmd@bot).

    Replies to the bot's messages also require an explicit @bot mention unless
    ``allow_reply=True`` is passed.
    """
    target = bot_username.lstrip("@").strip().lower()
    if target == "?":
        target = ""

    if allow_reply:
        if bot_id is not None and msg.reply_to_user_id == bot_id:
            return True
        if target and msg.reply_to_is_bot and msg.reply_to_username.lower() == target:
            return True
    if target and target in msg.mentions:
        return True
    if target and msg.text:
        esc = re.escape(target)
        if re.search(rf"(?<![A-Za-z0-9_@])@{esc}(?![A-Za-z0-9_])", msg.text, flags=re.IGNORECASE):
            return True
        if re.match(rf"^/[A-Za-z0-9_]+@{esc}(?=$|\s)", msg.text.strip(), flags=re.IGNORECASE):
            return True
    return False


def strip_bot_mention(text: str, bot_username: str) -> str:
    """Remove @bot_username mentions (and /cmd@bot_username suffix) cleanly from text."""
    target = bot_username.lstrip("@").strip()
    if not text or not target or target == "?":
        return text
    esc = re.escape(target)
    cleaned = re.sub(
        rf"^(\s*/[A-Za-z0-9_]+)@{esc}(?=$|\s)",
        r"\1",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        rf"(?<![A-Za-z0-9_@])@{esc}(?![A-Za-z0-9_])",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Collapse horizontal spaces created by removal while preserving line breaks.
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in cleaned.splitlines()]
    return "\n".join(line for line in lines if line or len(lines) > 1).strip()


def chunk_message(text: str, max_len: int = 4096) -> list[str]:
    if not text:
        return []
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            if remaining:
                chunks.append(remaining)
            break
        cut = remaining.rfind("\n", 0, max_len)
        if cut <= 0:
            cut = max_len
        chunk = remaining[:cut]
        if chunk:
            chunks.append(chunk)
        if cut < len(remaining) and remaining[cut:cut + 1] == "\n":
            remaining = remaining[cut + 1:]
        else:
            remaining = remaining[cut:]
    return chunks


import httpx


def _decode_json(r: httpx.Response, op: str) -> dict[str, Any]:
    try:
        data = r.json()
    except ValueError as exc:
        raise RuntimeError(f"telegram {op} returned invalid JSON (HTTP {r.status_code})") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"telegram {op} returned unexpected payload (HTTP {r.status_code})")
    return data


class TelegramClient:
    """Thin async wrapper around the Telegram bot HTTP API."""

    def __init__(self, bot_token: str, *, base_url: str = "https://api.telegram.org") -> None:
        self._base_url = base_url.rstrip("/")
        self._base = f"{self._base_url}/bot{bot_token}"
        self._bot_token = bot_token
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "TelegramClient":
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(35.0))
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._client is not None
        await self._client.aclose()
        self._client = None

    async def get_me(self) -> dict[str, Any]:
        assert self._client is not None
        r = await self._client.get(f"{self._base}/getMe")
        data = _decode_json(r, "getMe")
        if not data.get("ok"):
            raise RuntimeError(f"telegram getMe failed: {data.get('description')}")
        return dict(data.get("result") or {})

    async def get_updates(self, offset: int, timeout: int = 30) -> list[dict[str, Any]]:
        assert self._client is not None
        r = await self._client.get(f"{self._base}/getUpdates", params={
            "offset": offset,
            "timeout": timeout,
            "allowed_updates": '["message","callback_query"]',
        })
        data = _decode_json(r, "getUpdates")
        if not data.get("ok"):
            raise RuntimeError(f"telegram getUpdates failed: {data.get('description')}")
        return list(data.get("result") or [])

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        keyboard: InlineKeyboard | None = None,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> int | None:
        assert self._client is not None
        first_message_id: int | None = None
        chunks = chunk_message(text)
        for i, chunk in enumerate(chunks):
            payload: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
            if parse_mode:
                payload["parse_mode"] = parse_mode
            if i == 0 and keyboard is not None:
                payload["reply_markup"] = {"inline_keyboard": keyboard}
            if i == 0 and reply_to_message_id is not None:
                payload["reply_to_message_id"] = reply_to_message_id
                payload["allow_sending_without_reply"] = True
            r = await self._client.post(f"{self._base}/sendMessage", json=payload)
            data = _decode_json(r, "sendMessage")
            if not data.get("ok"):
                desc = str(data.get("description", ""))
                # If a formatted chunk failed entity parsing (e.g. split HTML tag), retry as plain text.
                if parse_mode and "can't parse entities" in desc.lower():
                    fallback = dict(payload)
                    fallback.pop("parse_mode", None)
                    r = await self._client.post(f"{self._base}/sendMessage", json=fallback)
                    data = _decode_json(r, "sendMessage")
                if not data.get("ok"):
                    raise RuntimeError(f"sendMessage failed: {data.get('description')}")
            if i == 0:
                result = data.get("result") or {}
                mid = result.get("message_id")
                if isinstance(mid, int):
                    first_message_id = mid
        return first_message_id

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        keyboard: InlineKeyboard | None = None,
        parse_mode: str | None = None,
    ) -> None:
        assert self._client is not None
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if keyboard is not None:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        else:
            payload["reply_markup"] = {"inline_keyboard": []}
        r = await self._client.post(f"{self._base}/editMessageText", json=payload)
        data = _decode_json(r, "editMessageText")
        if not data.get("ok"):
            desc = str(data.get("description", "")).lower()
            if "not modified" in desc:
                return
            raise RuntimeError(f"editMessageText failed: {data.get('description')}")

    async def answer_callback_query(
        self,
        callback_query_id: str,
        *,
        text: str = "",
    ) -> None:
        assert self._client is not None
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        r = await self._client.post(f"{self._base}/answerCallbackQuery", json=payload)
        data = _decode_json(r, "answerCallbackQuery")
        if not data.get("ok"):
            return

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        assert self._client is not None
        r = await self._client.post(
            f"{self._base}/sendChatAction",
            json={"chat_id": chat_id, "action": action},
        )
        data = _decode_json(r, "sendChatAction")
        if not data.get("ok"):
            raise RuntimeError(f"sendChatAction failed: {data.get('description')}")

    async def _send_media(
        self,
        endpoint: str,
        field_name: str,
        chat_id: int,
        content: bytes,
        *,
        filename: str,
        caption: str = "",
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> int | None:
        assert self._client is not None
        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        form: dict[str, str] = {"chat_id": str(chat_id)}
        if caption:
            form["caption"] = caption[:1024]
            if parse_mode:
                form["parse_mode"] = parse_mode
        if reply_to_message_id is not None:
            form["reply_to_message_id"] = str(reply_to_message_id)
            form["allow_sending_without_reply"] = "true"
        files = {field_name: (filename, content, mime_type)}
        r = await self._client.post(
            f"{self._base}/{endpoint}",
            data=form,
            files=files,
            timeout=httpx.Timeout(60.0),
        )
        data = _decode_json(r, endpoint)
        if not data.get("ok"):
            desc = str(data.get("description", ""))
            if parse_mode and caption and "can't parse entities" in desc.lower():
                fallback = dict(form)
                fallback.pop("parse_mode", None)
                r = await self._client.post(
                    f"{self._base}/{endpoint}",
                    data=fallback,
                    files={field_name: (filename, content, mime_type)},
                    timeout=httpx.Timeout(60.0),
                )
                data = _decode_json(r, endpoint)
            if not data.get("ok"):
                raise RuntimeError(f"{endpoint} failed: {data.get('description')}")
        result = data.get("result") or {}
        mid = result.get("message_id")
        return mid if isinstance(mid, int) else None

    async def send_photo(
        self,
        chat_id: int,
        photo: bytes,
        *,
        filename: str = "image.png",
        caption: str = "",
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> int | None:
        return await self._send_media(
            "sendPhoto",
            "photo",
            chat_id,
            photo,
            filename=filename,
            caption=caption,
            parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
        )

    async def send_document(
        self,
        chat_id: int,
        document: bytes,
        *,
        filename: str = "file.bin",
        caption: str = "",
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> int | None:
        return await self._send_media(
            "sendDocument",
            "document",
            chat_id,
            document,
            filename=filename,
            caption=caption,
            parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
        )

    async def get_file(self, file_id: str) -> bytes:
        assert self._client is not None
        r = await self._client.get(f"{self._base}/getFile", params={"file_id": file_id})
        data = _decode_json(r, "getFile")
        if not data.get("ok"):
            raise RuntimeError(f"getFile failed: {data.get('description')}")
        file_path = data["result"]["file_path"]
        r2 = await self._client.get(
            f"{self._base_url}/file/bot{self._bot_token}/{file_path}")
        r2.raise_for_status()
        return r2.content

    async def set_webhook(self, url: str, secret_token: str = "") -> dict[str, Any]:
        assert self._client is not None
        payload: dict[str, Any] = {"url": url}
        if secret_token:
            payload["secret_token"] = secret_token
        r = await self._client.post(f"{self._base}/setWebhook", json=payload)
        return _decode_json(r, "setWebhook")

    async def delete_webhook(self) -> dict[str, Any]:
        assert self._client is not None
        r = await self._client.post(f"{self._base}/deleteWebhook")
        return _decode_json(r, "deleteWebhook")

    async def set_my_commands(
        self,
        commands: list[dict[str, str]],
        *,
        scope: dict[str, Any] | None = None,
    ) -> None:
        assert self._client is not None
        payload: dict[str, Any] = {"commands": commands}
        if scope is not None:
            payload["scope"] = scope
        r = await self._client.post(f"{self._base}/setMyCommands", json=payload)
        data = _decode_json(r, "setMyCommands")
        if not data.get("ok"):
            raise RuntimeError(f"setMyCommands failed: {data.get('description')}")
