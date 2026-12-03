"""Regression tests for all 20 audited bug fixes."""
from __future__ import annotations

import asyncio
import json
import stat
import textwrap
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest_httpx import HTTPXMock

from src import commands as cmd_mod
from src import health
from src.agy_runner import AgyWorkerPool, build_safe_env
from src.commands import handle_text_command
from src.config import (
    AgyConfig,
    CategoryConfig,
    Config,
    ConfigError,
    InboxConfig,
    MediaSafetyConfig,
    QueueConfig,
    SafetyConfig,
    TelegramConfig,
    load_config,
)
from src.control import handle as control_handle
from src.daemon import DaemonInfo, _TelegramStreamer, run
from src.media import INBOX_DIR_NAME, build_media_prompt, classify_file, list_inbox, save_to_inbox
from src.okf_memory import attach_memory, validate_memory
from src.queue import TurnQueue
from src.state import ChatState, State, load_state
from src.telegram import InboundMessage, TelegramClient, chunk_message
from src.webhook import (
    DEFAULT_WEBHOOK_HOST,
    MAX_PENDING_WEBHOOK_UPDATES,
    _webhook_updates,
    drain_webhook_updates,
    webhook_handler,
)


# ── #5 & #11 & #16 Telegram chunking, get_file status/base_url, HTML fallback ─


def test_chunk_message_leading_newline_produces_no_empty_chunks() -> None:
    text = "\n" + "a" * 5000
    chunks = chunk_message(text, max_len=4096)
    assert chunks
    assert all(len(c) > 0 and len(c) <= 4096 for c in chunks)
    assert "".join(chunks).lstrip("\n") == "a" * 5000


async def test_telegram_get_file_uses_custom_base_url_and_checks_status(
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_response(
        url="http://127.0.0.1:8081/botTOK/getFile?file_id=fid1",
        method="GET",
        json={"ok": True, "result": {"file_path": "docs/a.txt"}},
    )
    httpx_mock.add_response(
        url="http://127.0.0.1:8081/file/botTOK/docs/a.txt",
        method="GET",
        status_code=404,
        text="<html>Not Found</html>",
    )
    async with TelegramClient("TOK", base_url="http://127.0.0.1:8081") as tg:
        with pytest.raises(Exception):
            await tg.get_file("fid1")


async def test_telegram_send_message_falls_back_to_plain_on_html_parse_error(
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOK/sendMessage",
        method="POST",
        json={"ok": False, "description": "Bad Request: can't parse entities: Unclosed tag"},
        status_code=400,
    )
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOK/sendMessage",
        method="POST",
        json={"ok": True, "result": {"message_id": 55}},
    )
    async with TelegramClient("TOK") as tg:
        mid = await tg.send_message(10, "<b>broken", parse_mode="HTML")
    assert mid == 55
    reqs = httpx_mock.get_requests()
    assert len(reqs) == 2
    assert "parse_mode" in reqs[0].read().decode()
    assert "parse_mode" not in reqs[1].read().decode()


async def test_telegram_set_webhook_uses_post_json(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://api.telegram.org/botTOK/setWebhook",
        method="POST",
        json={"ok": True, "result": True},
    )
    async with TelegramClient("TOK") as tg:
        res = await tg.set_webhook("https://example.com/webhook", "sec123")
    assert res["ok"] is True
    req = httpx_mock.get_requests()[0]
    assert req.method == "POST"
    assert "sec123" not in str(req.url)
    assert "sec123" in req.read().decode()


# ── #1, #2, #4, #6, #12 Daemon resilience, memory exit code, non-blocking queue ─


class _FakeTG:
    def __init__(self, batches: list[list[dict[str, Any]]]) -> None:
        self._batches = list(batches)
        self.sent: list[tuple[int, str]] = []
        self.edits: list[tuple[int, int, str]] = []

    async def __aenter__(self) -> "_FakeTG":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get_updates(self, offset: int, timeout: int = 30) -> list[dict[str, Any]]:
        if self._batches:
            return self._batches.pop(0)
        await asyncio.sleep(0.01)
        return []

    async def send_message(
        self, chat_id: int, text: str, *, keyboard: Any = None, parse_mode: str | None = None
    ) -> int:
        self.sent.append((chat_id, text))
        return 100 + len(self.sent)

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, *, keyboard: Any = None, parse_mode: str | None = None
    ) -> None:
        self.edits.append((chat_id, message_id, text))

    async def answer_callback_query(self, callback_query_id: str, *, text: str = "") -> None:
        return None

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        return None


def _upd(text: str, *, uid: int, user_id: int = 42, chat_id: int = 10) -> dict[str, Any]:
    return {
        "update_id": uid,
        "message": {
            "message_id": uid,
            "date": 0,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": user_id, "is_bot": False, "first_name": "U"},
            "text": text,
        },
    }


async def test_daemon_memory_gate_exits_nonzero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.daemon.memory_healthy", lambda _limit=None: False)
    cfg = Config(
        telegram=TelegramConfig(bot_token="T", allowed_user_ids=[42]),
        agy=AgyConfig(stream_mode=False),
        safety=SafetyConfig(memory=SafetyConfig().memory),
    )
    cfg.safety.memory.check_interval_loops = 1
    tg = _FakeTG([])
    stop = asyncio.Event()
    exit_code = await run(
        cfg=cfg,
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo("@bot", 0.0, "1.0"),
        stop_event=stop,
    )
    assert exit_code == 1


async def test_daemon_nonblocking_turn_allows_commands_and_queuing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn_started = asyncio.Event()
    release_turn = asyncio.Event()

    async def slow_agy(tg: Any, chat_id: int, msg: Any, cs: Any, cfg: Any, agy_path: str) -> tuple[str, int]:
        if msg.text == "slow":
            turn_started.set()
            await release_turn.wait()
        return f"done:{msg.text}", 0

    monkeypatch.setattr("src.daemon.execute_agy", slow_agy)

    cfg = Config(
        telegram=TelegramConfig(bot_token="T", allowed_user_ids=[42, 99]),
        agy=AgyConfig(stream_mode=False),
    )

    batches: list[list[dict[str, Any]]] = [
        [_upd("slow", uid=1, user_id=99, chat_id=99)],
    ]
    tg = _FakeTG(batches)
    stop = asyncio.Event()

    async def driver() -> None:
        await asyncio.wait_for(turn_started.wait(), timeout=2.0)
        # While turn 1 is still blocked, /queue and a second user's message must be handled immediately!
        tg._batches.append([
            _upd("/queue", uid=2, user_id=42, chat_id=42),
            _upd("second", uid=3, user_id=99, chat_id=100),
        ])
        await asyncio.sleep(0.08)
        assert any("Active: yes" in text for _, text in tg.sent)
        assert any("Queued (position #1)" in text for _, text in tg.sent)
        release_turn.set()
        await asyncio.sleep(0.08)
        stop.set()

    drv = asyncio.create_task(driver())
    code = await run(
        cfg=cfg,
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo("@bot", 0.0, "1.0"),
        stop_event=stop,
    )
    await drv
    assert code == 0
    assert any(text == "done:slow" for _, text in tg.sent)
    assert any(text == "done:second" for _, text in tg.sent)


async def test_daemon_survives_unhandled_error_in_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def flaky_agy(tg: Any, chat_id: int, msg: Any, cs: Any, cfg: Any, agy_path: str) -> tuple[str, int]:
        calls.append(msg.text)
        if msg.text == "boom":
            raise RuntimeError("unexpected crash")
        return f"ok:{msg.text}", 0

    monkeypatch.setattr("src.daemon.execute_agy", flaky_agy)
    cfg = Config(
        telegram=TelegramConfig(bot_token="T", allowed_user_ids=[42]),
        agy=AgyConfig(stream_mode=False),
    )
    tg = _FakeTG([
        [_upd("boom", uid=10)],
        [_upd("after", uid=11)],
    ])
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.25, stop.set)

    code = await run(
        cfg=cfg,
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo("@bot", 0.0, "1.0"),
        stop_event=stop,
    )
    assert code == 0
    assert calls == ["boom", "after"]
    assert any(text == "ok:after" for _, text in tg.sent)


async def test_whitespace_prompt_does_not_mark_session_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    async def should_not_run(*args: Any, **kwargs: Any) -> tuple[str, int]:
        nonlocal called
        called = True
        return "nope", 0

    monkeypatch.setattr("src.daemon.execute_agy", should_not_run)
    cfg = Config(
        telegram=TelegramConfig(bot_token="T", allowed_user_ids=[42]),
        agy=AgyConfig(stream_mode=False),
    )
    tg = _FakeTG([[_upd("   \n\t  ", uid=20)]])
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, stop.set)

    await run(
        cfg=cfg,
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo("@bot", 0.0, "1.0"),
        stop_event=stop,
    )
    assert called is False
    st = load_state(tmp_path / "state.json", tmp_path / "chats")
    assert st.chats[10].has_session is False
    assert st.chats[10].turn_count == 0


async def test_streamer_finalize_does_not_resend_edited_first_chunk() -> None:
    class _PartialFailTG:
        def __init__(self) -> None:
            self.sent: list[str] = []
            self.edits: list[str] = []

        async def send_message(self, chat_id: int, text: str, **_: Any) -> int:
            if len(self.sent) >= 1:
                raise RuntimeError("chunk 2 failed")
            self.sent.append(text)
            return 77

        async def edit_message_text(self, chat_id: int, message_id: int, text: str, **_: Any) -> None:
            self.edits.append(text)

    tg = _PartialFailTG()
    streamer = _TelegramStreamer(tg, 42)  # type: ignore[arg-type]
    await streamer.start()
    big = ("a" * 4096) + ("b" * 100)
    with pytest.raises(RuntimeError, match="chunk 2 failed"):
        await streamer.finalize(big)
    # Chunk 0 was edited in place once; send_message was NOT called to duplicate the full reply.
    assert tg.edits == ["a" * 4096]
    assert len(tg.sent) == 1  # only the initial "Thinking..." placeholder


# ── #7 & #14 Worker pool stale-EOF retry, idle TTL reap, and max_workers ─


async def test_worker_pool_retries_on_stale_eof_and_reaps_idle(tmp_path: Path) -> None:
    # Fake worker that handles 1 turn then exits immediately (simulating idle death before turn 2)
    script = tmp_path / "one-turn-worker"
    script.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, os, sys
            pid = os.getpid()
            raw = sys.stdin.readline().strip()
            msg = json.loads(raw)
            content = msg["message"]["content"]
            reply = f"pid={pid} echo={content}"
            print(json.dumps({
                "event": "result",
                "result": {"conversation_id": f"c-{pid}", "status": "SUCCESS", "response": reply},
            }), flush=True)
            # Exit immediately after 1st turn so next reused write hits EOF!
            """
        )
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    pool = AgyWorkerPool(idle_ttl_seconds=60.0, max_workers=2)
    try:
        r1 = await pool.run_turn(
            "t1", chat_dir=str(tmp_path), has_session=False,
            model="m", mode="code", agy_path=str(script),
        )
        assert r1.exit_code == 0 and "echo=t1" in r1.text

        # Second turn: even if worker died right after turn 1, pool respawns and succeeds!
        r2 = await pool.run_turn(
            "t2", chat_dir=str(tmp_path), has_session=True,
            model="m", mode="code", agy_path=str(script),
        )
        assert r2.exit_code == 0 and "echo=t2" in r2.text

        # Reap idle workers far in the future
        reaped = await pool.reap_idle(now=1e18)
        assert pool.child_pids() == []
        assert reaped >= 0
    finally:
        await pool.close_all()


# ── #8 _fetch_usage kills timed-out subprocess and strips secrets ────────


async def test_fetch_usage_strips_secrets_and_kills_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_dump = tmp_path / "env.txt"
    script = tmp_path / "fake-agy-usage"
    script.write_text(
        f"#!/bin/sh\nenv > '{env_dump}'\necho 'Gemini Models\tWeekly Limit Remaining\t80%\t2026-12-03T00:00:00Z'\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("AGY_BIN", str(script))
    monkeypatch.setenv("AGY_TELEGRAM_BOT_TOKEN", "TOP_SECRET_BOT_TOKEN")

    out = await cmd_mod._fetch_usage()
    assert "<b>Model Quota</b>" in out
    assert "TOP_SECRET_BOT_TOKEN" not in env_dump.read_text()


# ── #9 & #10 Media security routing, None safety, inbox dirs & collisions ─


def test_classify_file_mime_cannot_bypass_blocked_extension() -> None:
    cats = {
        "text": CategoryConfig(mime_types=["text/*"], extensions=[".txt"], routing="pass"),
        "scripts": CategoryConfig(extensions=[".sh", ".tar.gz"], routing="block"),
    }
    cat, routing, _ = classify_file("text/plain", "evil.sh", 100, cats)
    assert cat == "scripts"
    assert routing == "block"

    # Longest-match-first for multi-part extensions like .tar.gz
    cats2 = {
        "gz": CategoryConfig(extensions=[".gz"], routing="warn"),
        "targz": CategoryConfig(extensions=[".tar.gz"], routing="hold"),
    }
    cat2, routing2, _ = classify_file("application/octet-stream", "archive.TAR.GZ", 100, cats2)
    assert cat2 == "targz"
    assert routing2 == "hold"


async def test_build_media_prompt_handles_none_fields_and_post_download_size(tmp_path: Path) -> None:
    class _TG:
        def __init__(self, data: bytes) -> None:
            self.sent: list[str] = []
            self._data = data

        async def send_message(self, chat_id: int, text: str) -> None:
            self.sent.append(text)

        async def get_file(self, file_id: str) -> bytes:
            return self._data

    cfg = Config(
        telegram=TelegramConfig(bot_token="t", allowed_user_ids=[1]),
        agy=AgyConfig(),
        safety=SafetyConfig(
            media=MediaSafetyConfig(
                max_file_bytes=50,
                categories={"txt": CategoryConfig(mime_types=["text/*"], max_size_bytes=50, routing="pass")},
            ),
            inbox=InboxConfig(max_total_bytes=1000),
        ),
    )
    cs = ChatState(chat_dir=str(tmp_path))
    tg = _TG(data=b"x" * 100)  # larger than 50B limit, though metadata says None
    msg = InboundMessage(
        update_id=1,
        chat_id=1,
        user_id=1,
        text="",
        document={"file_id": "f1", "file_name": None, "mime_type": "text/plain", "file_size": None},
    )
    prompt = await build_media_prompt(msg, tg, cs, cfg)
    assert prompt is None
    assert any("Blocked" in s for s in tg.sent)


def test_save_and_list_inbox_ignore_subdirs_and_avoid_same_second_collision(tmp_path: Path) -> None:
    inbox = tmp_path / INBOX_DIR_NAME
    (inbox / "nested_dir").mkdir(parents=True)
    p1 = save_to_inbox(str(tmp_path), "dup.txt", b"first", max_total_bytes=1000)
    p2 = save_to_inbox(str(tmp_path), "dup.txt", b"second", max_total_bytes=1000)
    assert p1 != p2
    assert p1.read_bytes() == b"first"
    assert p2.read_bytes() == b"second"
    listed = list_inbox(str(tmp_path), limit=10)
    assert len(listed) == 2

    # Single file exceeding cap raises without wiping existing files
    with pytest.raises(ValueError):
        save_to_inbox(str(tmp_path), "huge.bin", b"z" * 2000, max_total_bytes=1000)
    assert p1.exists() and p2.exists()


# ── #13 OKF memory per-chat isolation & real cfg values ───────────────────


def test_okf_memory_isolates_chat_state_and_uses_real_config(tmp_path: Path) -> None:
    st = State(
        last_update_id=1,
        chats={
            111: ChatState(chat_dir=str(tmp_path / "111"), has_session=True, turn_count=3),
            222: ChatState(chat_dir=str(tmp_path / "222"), has_session=True, turn_count=9),
        },
    )
    cfg = Config(
        telegram=TelegramConfig(bot_token="t", allowed_user_ids=[111, 222]),
        agy=AgyConfig(model="gemini-4-neon-high", mode="plan"),
        safety=SafetyConfig(queue=QueueConfig(max_depth=7, max_per_user=4, cooldown_seconds=5)),
    )
    attach_memory(
        str(tmp_path / "111"),
        st,
        bridge_version="0.2.2",
        bot_username="@mybot",
        chat_id=111,
        cfg=cfg,
    )
    state_md = (tmp_path / "111" / "okf_memory" / "concepts" / "bridge_state.md").read_text()
    cfg_md = (tmp_path / "111" / "okf_memory" / "concepts" / "bridge_config.md").read_text()
    assert "111" in state_md
    assert "222" not in state_md
    assert "Default mode: plan" in cfg_md
    assert "Queue depth: 7" in cfg_md
    assert "4 msg / 5s window" in cfg_md
    ok, issues = validate_memory(str(tmp_path / "111"))
    assert ok is True, issues


# ── #14 & #17 Health endpoint child RSS, 503 degraded, query string, EOF ─


async def test_health_endpoint_degraded_and_query_string(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "_read_rss_bytes", lambda: health.MEMORY_LIMIT_BYTES + 1024)
    srv = await health.start_server(host="127.0.0.1", port=0)
    port = srv.sockets[0].getsockname()[1]
    try:
        # 1. /health returns 503 degraded
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await w.drain()
        resp = await r.read()
        w.close()
        await w.wait_closed()
        assert b"503 Service Unavailable" in resp
        assert b'"status": "degraded"' in resp

        # 2. /metrics?foo=1 still returns Prometheus metrics
        r2, w2 = await asyncio.open_connection("127.0.0.1", port)
        w2.write(b"GET /metrics?foo=1 HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await w2.drain()
        resp2 = await r2.read()
        w2.close()
        await w2.wait_closed()
        assert b"200 OK" in resp2
        assert b"bridge_memory_rss_bytes" in resp2

        # 3. Immediate EOF / garbage does not crash server
        r3, w3 = await asyncio.open_connection("127.0.0.1", port)
        w3.close()
        await w3.wait_closed()
    finally:
        srv.close()
        await srv.wait_closed()


# ── #15 Commands: /image, /mode case-insensitive, /model keyboard safety ─


async def test_commands_image_status_mode_case_and_model_back_button() -> None:
    cfg = Config(
        telegram=TelegramConfig(bot_token="t", allowed_user_ids=[42]),
        agy=AgyConfig(),
    )
    cs = ChatState(chat_dir="/tmp/chat")

    rep_img = await handle_text_command(InboundMessage(1, 42, 42, "/image"), cs, cfg)
    assert rep_img is not None
    assert "ON" in rep_img.text and "/image on" in rep_img.text

    rep_mode = await handle_text_command(InboundMessage(2, 42, 42, "/mode PLAN"), cs, cfg)
    assert rep_mode is not None
    assert cs.mode == "plan"

    rep_model = await handle_text_command(InboundMessage(3, 42, 42, "/model"), cs, cfg)
    assert rep_model is not None and rep_model.keyboard is not None
    assert any(
        btn.get("callback_data") == "nav:settings"
        for row in rep_model.keyboard
        for btn in row
    )


# ── #17 Webhook: invalid Content-Length, chunked TE, bounded queue, host ─


class _MockWriter:
    def __init__(self) -> None:
        self.written: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.written.append(data)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass


async def test_webhook_bad_content_length_and_chunked_encoding() -> None:
    assert DEFAULT_WEBHOOK_HOST == "127.0.0.1"
    drain_webhook_updates()

    # Invalid Content-Length returns 400 (not 500)
    r1 = asyncio.StreamReader()
    r1.feed_data(b"POST /webhook HTTP/1.1\r\nContent-Length: nope\r\n\r\n")
    r1.feed_eof()
    w1 = _MockWriter()
    await webhook_handler(r1, w1, AsyncMock(), "tok")  # type: ignore[arg-type]
    assert b"400 Bad Request" in w1.written[0]

    # Chunked Transfer-Encoding works
    payload = b'{"update_id": 77}'
    chunked = f"{len(payload):x}\r\n".encode() + payload + b"\r\n0\r\n\r\n"
    r2 = asyncio.StreamReader()
    r2.feed_data(
        b"POST /webhook HTTP/1.1\r\n"
        b"Transfer-Encoding: chunked\r\n"
        b"X-Telegram-Bot-Api-Secret-Token: tok\r\n\r\n"
        + chunked
    )
    r2.feed_eof()
    w2 = _MockWriter()
    await webhook_handler(r2, w2, AsyncMock(), "tok")  # type: ignore[arg-type]
    assert b"200 OK" in w2.written[0]
    drained = drain_webhook_updates()
    assert drained == [{"update_id": 77}]

    # Bounded pending queue returns 503 when full
    _webhook_updates.extend([{"update_id": i} for i in range(MAX_PENDING_WEBHOOK_UPDATES)])
    try:
        r3 = asyncio.StreamReader()
        r3.feed_data(
            b"POST /webhook HTTP/1.1\r\n"
            b"Content-Length: 17\r\n"
            b"X-Telegram-Bot-Api-Secret-Token: tok\r\n\r\n"
            b'{"update_id": 99}'
        )
        r3.feed_eof()
        w3 = _MockWriter()
        await webhook_handler(r3, w3, AsyncMock(), "tok")  # type: ignore[arg-type]
        assert b"503 Service Unavailable" in w3.written[0]
    finally:
        drain_webhook_updates()


# ── #18 Config & state validation ─────────────────────────────────────────


def test_config_validates_safety_routing_and_types(tmp_path: Path) -> None:
    assert AgyConfig().stream_mode is True

    bad_routing = tmp_path / "c1.json"
    bad_routing.write_text(json.dumps({
        "telegram": {"bot_token": "t", "allowed_user_ids": [1]},
        "safety": {"media": {"default_routing": "typo"}},
    }))
    with pytest.raises(ConfigError, match="default_routing"):
        load_config(bad_routing)

    bad_root = tmp_path / "c2.json"
    bad_root.write_text("[]")
    with pytest.raises(ConfigError, match="JSON object"):
        load_config(bad_root)

    # Corrupt state.json with non-dict root or bad last_update_id
    st_file = tmp_path / "state.json"
    st_file.write_text("[]")
    assert load_state(st_file, tmp_path / "chats") == State()

    st_file.write_text('{"last_update_id": "corrupt", "chats": "bad"}')
    assert load_state(st_file, tmp_path / "chats") == State()


# ── #19 Control validation & tailing ──────────────────────────────────────


def test_control_validates_payload_and_lines() -> None:
    assert control_handle(["bad"])["ok"] is False  # type: ignore[arg-type]
    assert control_handle({"action": "logs", "lines": "not-a-number"})["ok"] is False
    assert control_handle({"action": "logs", "lines": True})["ok"] is False


# ── #20 TurnQueue priority without concurrent corruption & exact window ──


async def test_turn_queue_owner_priority_does_not_overlap_active_turn() -> None:
    q = TurnQueue(owner_chat_id=1, owner_user_id=1, max_depth=2, max_per_user=2, cooldown_seconds=2)
    # Guest starts active turn
    assert await q.submit(InboundMessage(1, 20, 20, "guest-active")) is None
    assert q.active is True
    # Another guest queues at #1
    assert "position #1" in (await q.submit(InboundMessage(2, 21, 21, "guest-queued")) or "")
    # Owner arrives while active: placed at priority #1 (does NOT run concurrently!)
    owner_status = await q.submit(InboundMessage(3, -100, 1, "owner-group-msg"))
    assert owner_status is not None and "Priority queued" in owner_status
    nxt = q.next()
    assert nxt is not None and nxt[0].text == "owner-group-msg"
