"""Tests for src.daemon — orchestration with all I/O mocked."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from src.agy_runner import AgyResult
from src.config import AgyConfig, Config, TelegramConfig
from src.daemon import DaemonInfo, run
from src.state import load_state


pytestmark = pytest.mark.asyncio


@dataclass
class _FakeTelegram:
    updates_to_serve: list[list[dict[str, Any]]]
    sent_messages: list[tuple[int, str]]
    chat_actions: list[tuple[int, str]]

    async def __aenter__(self) -> "_FakeTelegram":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get_updates(self, offset: int, timeout: int = 30) -> list[dict[str, Any]]:
        if self.updates_to_serve:
            return self.updates_to_serve.pop(0)
        await asyncio.sleep(0)
        return []

    async def send_message(
        self, chat_id: int, text: str, *, keyboard: Any | None = None, parse_mode: str | None = None
    ) -> int | None:
        self.sent_messages.append((chat_id, text))
        return None

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, *, keyboard: Any | None = None, parse_mode: str | None = None
    ) -> None:
        self.sent_messages.append((chat_id, text))

    async def answer_callback_query(self, callback_query_id: str, *, text: str = "") -> None:
        return None

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        self.chat_actions.append((chat_id, action))


def _msg(text: str, *, update_id: int, user_id: int = 42, chat_id: int = 10) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 0,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": user_id, "is_bot": False, "first_name": "T"},
            "text": text,
        },
    }


def _cfg(*, stream_mode: bool = False) -> Config:
    return Config(
        telegram=TelegramConfig(
            bot_token="TOKEN",
            allowed_user_ids=[42],
            allowed_chat_ids=[],
        ),
        agy=AgyConfig(default_workdir="/tmp", model="", mode="code", stream_mode=stream_mode),
    )


async def _fake_execute_agy(
    tg: Any, chat_id: int, msg: Any, cs: Any, cfg: Any, agy_path: str,
) -> tuple[str, int]:
    return f"echo:{msg.text}", 0


async def test_run_replies_to_authorized_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path = tmp_path / "state.json"
    chats_root = tmp_path / "chats"
    tg = _FakeTelegram(
        updates_to_serve=[[_msg("hello", update_id=100)]],
        sent_messages=[],
        chat_actions=[],
    )
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, stop.set)

    monkeypatch.setattr("src.daemon.execute_agy", _fake_execute_agy)

    await run(
        cfg=_cfg(),
        state_path=state_path,
        chats_root=chats_root,
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo(bot_username="@bot", started_at=0.0, agy_version="1.0"),
        stop_event=stop,
    )

    assert tg.chat_actions and tg.chat_actions[0] == (10, "typing")
    assert len(tg.sent_messages) == 1
    chat_id, text = tg.sent_messages[0]
    assert chat_id == 10
    assert text == "echo:hello"

    persisted = load_state(state_path, chats_root)
    assert persisted.last_update_id == 100
    assert 10 in persisted.chats


async def test_run_drops_unauthorized_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tg = _FakeTelegram(
        updates_to_serve=[[_msg("hi", update_id=200, user_id=999)]],
        sent_messages=[],
        chat_actions=[],
    )
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, stop.set)

    monkeypatch.setattr("src.daemon.execute_agy", _fake_execute_agy)

    await run(
        cfg=_cfg(),
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo(bot_username="@bot", started_at=0.0, agy_version="1.0"),
        stop_event=stop,
    )
    assert tg.sent_messages == []
    assert tg.chat_actions == []


async def test_run_replies_with_error_when_agy_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing_agy(*args: Any, **kwargs: Any) -> tuple[str, int]:
        return "", 2

    monkeypatch.setattr("src.daemon.execute_agy", failing_agy)

    tg = _FakeTelegram(
        updates_to_serve=[[_msg("hi", update_id=300)]],
        sent_messages=[],
        chat_actions=[],
    )
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, stop.set)

    await run(
        cfg=_cfg(),
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo(bot_username="@bot", started_at=0.0, agy_version="1.0"),
        stop_event=stop,
    )
    assert len(tg.sent_messages) == 1
    _, text = tg.sent_messages[0]
    assert "agy error" in text


async def test_run_uses_continue_after_first_successful_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []

    async def recording_agy(tg: Any, chat_id: int, msg: Any, cs: Any, cfg: Any, agy_path: str) -> tuple[str, int]:
        calls.append(cs.has_session)
        return "ok", 0

    monkeypatch.setattr("src.daemon.execute_agy", recording_agy)

    tg = _FakeTelegram(
        updates_to_serve=[
            [_msg("first", update_id=400)],
            [_msg("second", update_id=401)],
        ],
        sent_messages=[],
        chat_actions=[],
    )
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.4, stop.set)

    await run(
        cfg=_cfg(),
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo(bot_username="@bot", started_at=0.0, agy_version="1.0"),
        stop_event=stop,
    )
    assert len(calls) == 2
    assert calls[0] is False
    assert calls[1] is True


async def test_run_logs_one_line_per_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import logging

    from src.agy_runner import AgyResult

    tg = _FakeTelegram(
        updates_to_serve=[[_msg("ping", update_id=500)]],
        sent_messages=[],
        chat_actions=[],
    )
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, stop.set)

    async def fake_run_agy(**kwargs: Any) -> AgyResult:
        return AgyResult(text=f"echo:{kwargs['prompt']}", exit_code=0, stderr="")

    monkeypatch.setattr("src.turn.run_agy", fake_run_agy)

    captured: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    import src.daemon as daemon_mod

    handler = _Capture()
    handler.setLevel(logging.INFO)
    daemon_mod.LOG.addHandler(handler)
    old_level = daemon_mod.LOG.level
    daemon_mod.LOG.setLevel(logging.INFO)
    try:
        await run(
            cfg=_cfg(),
            state_path=tmp_path / "state.json",
            chats_root=tmp_path / "chats",
            tg=tg,
            agy_path="/usr/bin/true",
            info=DaemonInfo(bot_username="@bot", started_at=0.0, agy_version="1.0"),
            stop_event=stop,
        )
    finally:
        daemon_mod.LOG.setLevel(old_level)
        daemon_mod.LOG.removeHandler(handler)

    turn_lines = [r for r in captured if r.message.startswith("turn ")]
    assert len(turn_lines) == 1
    msg = turn_lines[0].message
    assert "chat=10" in msg
    assert "exit=0" in msg
    assert "ms=" in msg
    assert "reply_len=" in msg


async def test_usage_command_sends_typing_and_html(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src import commands as cmd_mod

    async def _fake_fetch() -> str:
        return cmd_mod._format_usage_output(
            "Gemini Models\tWeekly Limit Remaining\t93%\t2026-12-03T07:13:10Z"
        )

    monkeypatch.setattr(cmd_mod, "_fetch_usage", _fake_fetch)
    monkeypatch.setattr("src.daemon._QUEUE.check_ratelimit", lambda _uid: (True, 0))

    tg = _FakeTelegram(
        updates_to_serve=[[_msg("/usage", update_id=500)]],
        sent_messages=[],
        chat_actions=[],
    )
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, stop.set)

    await run(
        cfg=_cfg(),
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo(bot_username="@bot", started_at=0.0, agy_version="1.0"),
        stop_event=stop,
    )

    assert (10, "typing") in tg.chat_actions
    assert len(tg.sent_messages) == 1
    assert tg.sent_messages[0][0] == 10
    assert "<b>Model Quota</b>" in tg.sent_messages[0][1]


async def test_run_dispatches_outbox_images_after_successful_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.media import OUTBOX_DIR_NAME

    sent_photos: list[tuple[int, str, bytes]] = []

    class _PhotoFakeTelegram(_FakeTelegram):
        async def send_photo(self, chat_id: int, photo: bytes, *, filename: str = "image.png", **_kw: Any) -> int:
            sent_photos.append((chat_id, filename, photo))
            return 77

    async def image_generating_agy(
        tg: Any, chat_id: int, msg: Any, cs: Any, cfg: Any, agy_path: str
    ) -> tuple[str, int]:
        outbox = Path(cs.chat_dir) / OUTBOX_DIR_NAME
        outbox.mkdir(parents=True, exist_ok=True)
        (outbox / "sunset.png").write_bytes(b"\x89PNGsunset")
        return "Image generated!", 0

    monkeypatch.setattr("src.daemon.execute_agy", image_generating_agy)

    tg = _PhotoFakeTelegram(
        updates_to_serve=[[_msg("draw a sunset", update_id=600)]],
        sent_messages=[],
        chat_actions=[],
    )
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, stop.set)

    await run(
        cfg=_cfg(),
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo(bot_username="@bot", started_at=0.0, agy_version="1.0"),
        stop_event=stop,
    )

    assert tg.sent_messages == [(10, "Image generated!")]
    assert sent_photos == [(10, "sunset.png", b"\x89PNGsunset")]
    assert (10, "upload_photo") in tg.chat_actions


async def test_group_mention_and_reply_filtering_with_trusted_group_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received_prompts: list[str] = []
    sent_with_reply: list[tuple[int, str, int | None]] = []

    class _GroupFakeTelegram(_FakeTelegram):
        async def send_message(
            self,
            chat_id: int,
            text: str,
            *,
            keyboard: Any | None = None,
            parse_mode: str | None = None,
            reply_to_message_id: int | None = None,
        ) -> int | None:
            self.sent_messages.append((chat_id, text))
            sent_with_reply.append((chat_id, text, reply_to_message_id))
            return None

    async def recording_agy(
        tg: Any, chat_id: int, msg: Any, cs: Any, cfg: Any, agy_path: str
    ) -> tuple[str, int]:
        received_prompts.append(msg.text)
        return f"ans:{msg.text}", 0

    monkeypatch.setattr("src.daemon.execute_agy", recording_agy)
    monkeypatch.setattr("src.daemon._QUEUE.check_ratelimit", lambda _uid: (True, 0))

    group_cfg = Config(
        telegram=TelegramConfig(
            bot_token="TOKEN",
            allowed_user_ids=[42],
            allowed_chat_ids=[-100555],
            group_require_mention=True,
            group_allow_all_members=True,
        ),
        agy=AgyConfig(default_workdir="/tmp", model="", mode="code", stream_mode=False),
    )

    updates = [
        # 1. Normal group chat without mention -> must be ignored
        {
            "update_id": 701,
            "message": {
                "message_id": 11,
                "date": 0,
                "chat": {"id": -100555, "type": "supergroup"},
                "from": {"id": 888, "is_bot": False, "first_name": "Member"},
                "text": "what is for lunch",
            },
        },
        # 2. Group @mention by a non-owner member in whitelisted group -> must reply & strip @bot
        {
            "update_id": 702,
            "message": {
                "message_id": 12,
                "date": 0,
                "chat": {"id": -100555, "type": "supergroup"},
                "from": {"id": 888, "is_bot": False, "first_name": "Member"},
                "text": "@bot draw a dog",
                "entities": [{"offset": 0, "length": 4, "type": "mention"}],
            },
        },
        # 3a. Direct reply to bot's message WITHOUT @bot -> must be ignored
        {
            "update_id": 703,
            "message": {
                "message_id": 13,
                "date": 0,
                "chat": {"id": -100555, "type": "supergroup"},
                "from": {"id": 889, "is_bot": False, "first_name": "Other"},
                "text": "haha nice pic",
                "reply_to_message": {
                    "message_id": 100,
                    "from": {"id": 5000, "is_bot": True, "username": "bot"},
                },
            },
        },
        # 3b. Direct reply to bot's message WITH @bot -> must respond
        {
            "update_id": 7035,
            "message": {
                "message_id": 15,
                "date": 0,
                "chat": {"id": -100555, "type": "supergroup"},
                "from": {"id": 889, "is_bot": False, "first_name": "Other"},
                "text": "@bot add sunglasses",
                "entities": [{"offset": 0, "length": 4, "type": "mention"}],
                "reply_to_message": {
                    "message_id": 100,
                    "from": {"id": 5000, "is_bot": True, "username": "bot"},
                },
            },
        },
        # 4. /id@bot command in group -> returns Chat ID and User ID
        {
            "update_id": 704,
            "message": {
                "message_id": 14,
                "date": 0,
                "chat": {"id": -100555, "type": "supergroup"},
                "from": {"id": 42, "is_bot": False, "first_name": "Owner"},
                "text": "/id@bot",
                "entities": [{"offset": 0, "length": 7, "type": "bot_command"}],
            },
        },
        # 5. Private DM from owner without @mention -> still responds directly without reply_to
        _msg("dm ping", update_id=705, user_id=42, chat_id=42),
    ]

    tg = _GroupFakeTelegram(updates_to_serve=[updates], sent_messages=[], chat_actions=[])
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.3, stop.set)

    await run(
        cfg=group_cfg,
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo(bot_username="@bot", started_at=0.0, agy_version="1.0", bot_id=5000),
        stop_event=stop,
    )

    # Owner DM ("dm ping") has queue priority over queued non-owner message ("add sunglasses")
    assert received_prompts == ["[Member] draw a dog", "dm ping", "[Other] add sunglasses"]
    assert any(cid == -100555 and "Chat ID: -100555" in txt and rmid == 14 for cid, txt, rmid in sent_with_reply)
    assert (-100555, "ans:[Member] draw a dog", 12) in sent_with_reply
    assert (-100555, "ans:[Other] add sunglasses", 15) in sent_with_reply
    assert (42, "ans:dm ping", None) in sent_with_reply


async def test_group_non_admin_callback_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toasts: list[str] = []

    class _CbFakeTelegram(_FakeTelegram):
        async def answer_callback_query(self, callback_query_id: str, *, text: str = "") -> None:
            toasts.append(text)

    group_cfg = Config(
        telegram=TelegramConfig(
            bot_token="TOKEN",
            allowed_user_ids=[42],
            allowed_chat_ids=[-100555],
            group_require_mention=True,
            group_allow_all_members=True,
        ),
        agy=AgyConfig(default_workdir="/tmp", model="", mode="code", stream_mode=False),
    )
    cb_update = {
        "update_id": 801,
        "callback_query": {
            "id": "cb1",
            "from": {"id": 888, "is_bot": False, "first_name": "Member"},
            "message": {
                "message_id": 50,
                "chat": {"id": -100555, "type": "supergroup"},
            },
            "data": "R",
        },
    }
    tg = _CbFakeTelegram(updates_to_serve=[[cb_update]], sent_messages=[], chat_actions=[])
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, stop.set)

    await run(
        cfg=group_cfg,
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo(bot_username="@bot", started_at=0.0, agy_version="1.0", bot_id=5000),
        stop_event=stop,
    )
    assert toasts == ["Admin only"]
    assert tg.sent_messages == []


async def test_memory_gate_evicts_idle_worker_before_restarting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.config import MemoryConfig, SafetyConfig

    evictions = 0

    async def fake_evict_one_idle() -> bool:
        nonlocal evictions
        if evictions == 0:
            evictions += 1
            return True
        return False

    def fake_memory_healthy(_limit: int | None = None) -> bool:
        # Unhealthy until one idle worker is evicted, then healthy.
        return evictions >= 1

    monkeypatch.setattr("src.daemon.WORKER_POOL.evict_one_idle", fake_evict_one_idle)
    monkeypatch.setattr("src.daemon.memory_healthy", fake_memory_healthy)

    cfg = Config(
        telegram=TelegramConfig(bot_token="TOKEN", allowed_user_ids=[42]),
        agy=AgyConfig(default_workdir="/tmp", model="", mode="code", stream_mode=False),
        safety=SafetyConfig(memory=MemoryConfig(limit_bytes=1024, check_interval_loops=1)),
    )
    tg = _FakeTelegram(updates_to_serve=[], sent_messages=[], chat_actions=[])
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.15, stop.set)

    code = await run(
        cfg=cfg,
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo(bot_username="@bot", started_at=0.0, agy_version="1.0"),
        stop_event=stop,
    )
    assert evictions == 1
    assert code == 0


async def test_failed_turn_outbox_image_does_not_leak_to_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.media import OUTBOX_DIR_NAME

    sent_photos: list[tuple[int, str, bytes]] = []
    call_num = 0

    class _PhotoFakeTelegram(_FakeTelegram):
        async def send_photo(self, chat_id: int, photo: bytes, *, filename: str = "image.png", **_kw: Any) -> int:
            sent_photos.append((chat_id, filename, photo))
            return 88

    async def flaky_agy(
        tg: Any, chat_id: int, msg: Any, cs: Any, cfg: Any, agy_path: str
    ) -> tuple[str, int]:
        nonlocal call_num
        call_num += 1
        if call_num == 1:
            outbox = Path(cs.chat_dir) / OUTBOX_DIR_NAME
            outbox.mkdir(parents=True, exist_ok=True)
            (outbox / "partial.png").write_bytes(b"\x89PNGpartial")
            return "timed out", 124
        return "plain text answer", 0

    monkeypatch.setattr("src.daemon.execute_agy", flaky_agy)
    monkeypatch.setattr("src.daemon._QUEUE.check_ratelimit", lambda _uid: (True, 0))

    tg = _PhotoFakeTelegram(
        updates_to_serve=[
            [_msg("turn 1", update_id=901)],
            [_msg("turn 2", update_id=902)],
        ],
        sent_messages=[],
        chat_actions=[],
    )
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.3, stop.set)

    await run(
        cfg=_cfg(),
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo(bot_username="@bot", started_at=0.0, agy_version="1.0"),
        stop_event=stop,
    )
    assert call_num == 2
    assert sent_photos == []


async def test_bot_identity_recovers_via_get_me_retry_for_group_mentions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_me_calls = 0

    class _RetryIdentityTG(_FakeTelegram):
        async def get_me(self) -> dict[str, Any]:
            nonlocal get_me_calls
            get_me_calls += 1
            return {"id": 5000, "username": "recovered_bot"}

    monkeypatch.setattr("src.daemon.execute_agy", _fake_execute_agy)
    monkeypatch.setattr("src.daemon._QUEUE.check_ratelimit", lambda _uid: (True, 0))

    group_cfg = Config(
        telegram=TelegramConfig(
            bot_token="TOKEN",
            allowed_user_ids=[42],
            allowed_chat_ids=[-100555],
            group_require_mention=True,
            group_allow_all_members=True,
        ),
        agy=AgyConfig(default_workdir="/tmp", model="", mode="code", stream_mode=False),
    )
    upd = {
        "update_id": 910,
        "message": {
            "message_id": 22,
            "date": 0,
            "chat": {"id": -100555, "type": "supergroup"},
            "from": {"id": 42, "is_bot": False, "first_name": "Owner"},
            "text": "@recovered_bot hello",
            "entities": [{"offset": 0, "length": 14, "type": "mention"}],
        },
    }
    tg = _RetryIdentityTG(updates_to_serve=[[upd]], sent_messages=[], chat_actions=[])
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, stop.set)

    await run(
        cfg=group_cfg,
        state_path=tmp_path / "state.json",
        chats_root=tmp_path / "chats",
        tg=tg,
        agy_path="/usr/bin/true",
        info=DaemonInfo(bot_username="?", started_at=0.0, agy_version="1.0", bot_id=None),
        stop_event=stop,
    )
    assert get_me_calls == 1
    assert tg.sent_messages == [(-100555, "echo:[Owner] hello")]


async def test_whitespace_reply_normalizes_and_streamer_fallback_preserves_reply_id() -> None:
    from src.daemon import _TelegramStreamer

    sent_calls: list[tuple[int, str, int | None]] = []

    class _FailingEditTG:
        async def send_message(
            self,
            chat_id: int,
            text: str,
            *,
            keyboard: Any | None = None,
            parse_mode: str | None = None,
            reply_to_message_id: int | None = None,
        ) -> int | None:
            sent_calls.append((chat_id, text, reply_to_message_id))
            return 10

        async def edit_message_text(self, *_a: Any, **_kw: Any) -> None:
            raise RuntimeError("message to edit not found")

    tg = _FailingEditTG()
    streamer = _TelegramStreamer(tg, -1001, reply_to_message_id=77)
    await streamer.start()
    await streamer.finalize("   \n\t  ")
    assert sent_calls[0] == (-1001, "💭 Thinking…", 77)
    assert sent_calls[1] == (-1001, "(empty reply)", 77)
