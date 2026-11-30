"""Webhook server — HTTP handler for Telegram webhook delivery."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.daemon import _TelegramLike

LOG = logging.getLogger("antigravity_telegram_bridge")

WEBHOOK_PATH = "/webhook"
MAX_WEBHOOK_BODY_BYTES = 1_048_576  # 1 MiB
MAX_PENDING_WEBHOOK_UPDATES = 1000
DEFAULT_WEBHOOK_HOST = "127.0.0.1"


def _verify_secret(body: bytes, header: str, token: str) -> bool:
    """Verify Telegram's X-Telegram-Bot-Api-Secret-Token header (constant-time)."""
    if not header or not token:
        return False
    return hmac.compare_digest(header, token)


async def _send_status(writer: asyncio.StreamWriter, status: str) -> None:
    writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
    await writer.drain()
    writer.close()
    wait_closed = getattr(writer, "wait_closed", None)
    if callable(wait_closed):
        try:
            await wait_closed()
        except Exception:
            pass


def _decode_chunked(data: bytes) -> bytes:
    """Decode HTTP/1.1 chunked transfer-encoding with size cap."""
    out = bytearray()
    pos = 0
    n = len(data)
    while pos < n:
        crlf = data.find(b"\r\n", pos)
        if crlf == -1:
            raise ValueError("incomplete chunk size line")
        size_line = data[pos:crlf].split(b";", 1)[0].strip()
        chunk_size = int(size_line, 16)
        if chunk_size < 0:
            raise ValueError("negative chunk size")
        pos = crlf + 2
        if chunk_size == 0:
            return bytes(out)
        if len(out) + chunk_size > MAX_WEBHOOK_BODY_BYTES:
            raise OverflowError("chunked body exceeds limit")
        if pos + chunk_size + 2 > n:
            raise ValueError("incomplete chunk payload")
        out.extend(data[pos:pos + chunk_size])
        pos += chunk_size + 2
    raise ValueError("missing terminating zero chunk")


async def webhook_handler(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    tg: "_TelegramLike", token: str,
) -> None:
    """Handle one incoming webhook request."""
    try:
        raw = bytearray()
        content_length: int | None = None
        is_chunked = False
        body_start = 0
        while True:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=5)
            if not chunk:
                break
            raw.extend(chunk)
            if b"\r\n\r\n" in raw:
                headers_end = raw.index(b"\r\n\r\n")
                body_start = headers_end + 4
                header_text = bytes(raw[:headers_end]).decode("utf-8", errors="replace")
                for line in header_text.split("\r\n")[1:]:
                    low = line.lower()
                    if low.startswith("content-length:"):
                        try:
                            content_length = int(line.split(":", 1)[1].strip())
                        except ValueError:
                            await _send_status(writer, "400 Bad Request")
                            return
                    elif low.startswith("transfer-encoding:") and "chunked" in low:
                        is_chunked = True

                if content_length is not None:
                    if content_length < 0 or content_length > MAX_WEBHOOK_BODY_BYTES:
                        await _send_status(writer, "413 Payload Too Large")
                        return
                    while len(raw) - body_start < content_length:
                        more = await asyncio.wait_for(reader.read(4096), timeout=5)
                        if not more:
                            break
                        raw.extend(more)
                        if len(raw) - body_start > MAX_WEBHOOK_BODY_BYTES:
                            await _send_status(writer, "413 Payload Too Large")
                            return
                elif is_chunked:
                    while b"0\r\n\r\n" not in raw[body_start:]:
                        more = await asyncio.wait_for(reader.read(4096), timeout=5)
                        if not more:
                            break
                        raw.extend(more)
                        if len(raw) - body_start > MAX_WEBHOOK_BODY_BYTES + 65_536:
                            await _send_status(writer, "413 Payload Too Large")
                            return
                break
            if len(raw) > 65_536:
                await _send_status(writer, "431 Request Header Fields Too Large")
                return

        if b"\r\n\r\n" not in raw:
            await _send_status(writer, "400 Bad Request")
            return

        headers_end = raw.index(b"\r\n\r\n")
        header_lines = bytes(raw[:headers_end]).decode("utf-8", errors="replace").split("\r\n")
        req_parts = header_lines[0].split(" ")
        method = req_parts[0] if len(req_parts) >= 1 else ""
        path = req_parts[1].split("?", 1)[0] if len(req_parts) >= 2 else ""

        if path != WEBHOOK_PATH:
            await _send_status(writer, "404 Not Found")
            return
        if method != "POST":
            await _send_status(writer, "405 Method Not Allowed")
            return

        body = bytes(raw[headers_end + 4:])
        if is_chunked:
            try:
                body = _decode_chunked(body)
            except OverflowError:
                await _send_status(writer, "413 Payload Too Large")
                return
            except ValueError:
                await _send_status(writer, "400 Bad Request")
                return
        elif content_length is not None and len(body) > content_length:
            body = body[:content_length]
        if len(body) > MAX_WEBHOOK_BODY_BYTES:
            await _send_status(writer, "413 Payload Too Large")
            return

        secret_header = ""
        for line in header_lines[1:]:
            if line.lower().startswith("x-telegram-bot-api-secret-token:"):
                secret_header = line.split(":", 1)[1].strip()
                break

        if not _verify_secret(body, secret_header, token):
            await _send_status(writer, "403 Forbidden")
            return

        try:
            update = json.loads(body)
        except json.JSONDecodeError:
            await _send_status(writer, "400 Bad Request")
            return
        if not isinstance(update, dict):
            await _send_status(writer, "400 Bad Request")
            return

        if len(_webhook_updates) >= MAX_PENDING_WEBHOOK_UPDATES:
            LOG.warning("webhook queue full (%d); rejecting with 503", len(_webhook_updates))
            await _send_status(writer, "503 Service Unavailable")
            return

        _webhook_updates.append(update)
        await _send_status(writer, "200 OK")
    except Exception as e:
        LOG.debug("webhook handler error: %s", e)
        try:
            await _send_status(writer, "500 Internal Server Error")
        except Exception:
            pass


_webhook_updates: list[dict] = []


def drain_webhook_updates() -> list[dict]:
    """Return and clear pending webhook updates."""
    updates = list(_webhook_updates)
    _webhook_updates.clear()
    return updates


async def start_webhook_server(
    port: int, tg: "_TelegramLike", token: str, *, host: str | None = None,
) -> None:
    """Start a local HTTP server to receive Telegram webhook callbacks."""
    bind_host = host or os.environ.get("CTI_WEBHOOK_HOST") or DEFAULT_WEBHOOK_HOST
    server = await asyncio.start_server(
        lambda r, w: webhook_handler(r, w, tg, token),
        host=bind_host, port=port,
    )
    LOG.info("webhook server listening on %s:%d", bind_host, port)
    async with server:
        await server.serve_forever()
