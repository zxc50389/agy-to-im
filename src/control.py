"""Plugin-tool entry point: start | stop | status | logs | setup."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from src.agy_runner import build_safe_env

SERVICE = "antigravity-telegram-bridge.service"
LOG_FILE = Path.home() / ".antigravity" / "bridge" / "logs" / "bridge.log"
_TAIL_CHUNK_BYTES = 8192


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True, text=True, check=False, timeout=15)


def _tail_file(path: Path, lines: int) -> str:
    """Read the last `lines` lines without loading the entire file into memory."""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        chunks: list[bytes] = []
        newline_count = 0
        while pos > 0 and newline_count <= lines:
            read_size = min(_TAIL_CHUNK_BYTES, pos)
            pos -= read_size
            f.seek(pos)
            buf = f.read(read_size)
            chunks.append(buf)
            newline_count += buf.count(b"\n")
    data = b"".join(reversed(chunks)).decode("utf-8", errors="replace")
    return "\n".join(data.splitlines()[-lines:])


def _action_start() -> dict[str, Any]:
    res = _systemctl("start", SERVICE)
    ok = res.returncode == 0
    return {"ok": ok,
            "output": (res.stdout + res.stderr).strip() or ("started" if ok else "failed")}


def _action_stop() -> dict[str, Any]:
    res = _systemctl("stop", SERVICE)
    return {"ok": res.returncode == 0,
            "output": (res.stdout + res.stderr).strip() or "stopped"}


def _action_status() -> dict[str, Any]:
    res = _systemctl("status", SERVICE, "--no-pager")
    return {"ok": res.returncode in (0, 3),
            "output": (res.stdout + res.stderr).strip()}


def _action_logs(lines: int = 50) -> dict[str, Any]:
    lines = max(1, int(lines))
    if LOG_FILE.exists():
        return {"ok": True, "output": _tail_file(LOG_FILE, lines)}
    res = subprocess.run(
        ["journalctl", "--user", "-u", SERVICE, "-n", str(lines), "--no-pager"],
        capture_output=True, text=True, check=False, timeout=15)
    return {"ok": res.returncode == 0,
            "output": res.stdout.strip() or res.stderr.strip()}


def _cfg_path() -> Path:
    env_path = os.environ.get("AGY_BRIDGE_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    return Path(__file__).resolve().parent.parent / "config.json"


def _check_config(report: list[str]) -> Any:
    try:
        from src.config import load_config
        return load_config(_cfg_path())
    except Exception as err:
        report.append(f"✗ config error: {err}")
        return None


def _check_agy(report: list[str]) -> None:
    agy_bin = os.environ.get("AGY_BIN") or "agy"
    try:
        k = subprocess.run(
            [agy_bin, "--version"],
            env=build_safe_env(),
            capture_output=True, text=True, check=False, timeout=10,
        )
        if k.returncode == 0:
            report.append(f"✓ agy CLI: {k.stdout.strip()}")
        else:
            report.append(f"✗ agy --version failed: {k.stderr.strip()}")
    except FileNotFoundError:
        report.append("✗ agy CLI not on PATH")
    except subprocess.TimeoutExpired:
        report.append("✗ agy --version timed out")


def _check_agy_auth(report: list[str]) -> None:
    # agy stores auth under ~/.gemini/antigravity-cli/. A lightweight proxy is
    # the presence of the app data dir plus an installation id.
    auth_dir = Path.home() / ".gemini" / "antigravity-cli"
    if auth_dir.exists():
        report.append(f"✓ agy auth dir exists ({auth_dir})")
    else:
        report.append(
            f"✗ agy auth dir missing at {auth_dir} — run `agy` interactively once to log in"
        )


def _check_telegram(report: list[str], bot_token: str) -> None:
    try:
        import httpx
        r = httpx.get(f"https://api.telegram.org/bot{bot_token}/getMe", timeout=10)
        d = r.json()
        if d.get("ok"):
            report.append(f"✓ telegram token valid (bot @{d['result'].get('username')})")
        else:
            report.append(f"✗ telegram token rejected: {d.get('description')}")
    except Exception as err:
        report.append(f"✗ telegram check failed: {err}")


def _action_setup() -> dict[str, Any]:
    report = [f"config: {_cfg_path()}"]
    cfg = _check_config(report)
    if cfg is None:
        return {"ok": False, "output": "\n".join(report)}
    _check_agy(report)
    _check_agy_auth(report)
    _check_telegram(report, cfg.telegram.bot_token)
    ok = not any(line.startswith("✗") for line in report)
    return {"ok": ok, "output": "\n".join(report)}


def handle(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"ok": False, "output": "payload must be a JSON object"}
    action = payload.get("action")
    handlers = {"start": _action_start, "stop": _action_stop,
                "status": _action_status, "setup": _action_setup}
    if action == "logs":
        raw_lines = payload.get("lines")
        if raw_lines is None:
            lines = 50
        elif isinstance(raw_lines, bool):
            return {"ok": False, "output": "lines must be an integer"}
        else:
            try:
                lines = int(raw_lines)
            except (TypeError, ValueError):
                return {"ok": False, "output": f"invalid lines value: {raw_lines!r}"}
        return _action_logs(lines)
    fn = handlers.get(action)
    if fn:
        return fn()
    return {"ok": False, "output": f"unknown action: {action!r}"}


def main() -> None:  # pragma: no cover
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as err:
        print(json.dumps({"ok": False, "output": f"invalid JSON: {err}"}))
        sys.exit(1)
    print(json.dumps(handle(payload)))


if __name__ == "__main__":
    main()
