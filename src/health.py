"""HTTP health/metrics endpoint — zero-dependency asyncio server."""
from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Callable

HEALTH_HOST = "127.0.0.1"
HEALTH_PORT = int(os.environ.get("AGY_BRIDGE_HEALTH_PORT") or "9099")
# Self-restart if resident memory exceeds this threshold (bytes).
# 768 MiB — healthy state is 20–100MB.
MEMORY_LIMIT_BYTES = int(os.environ.get("AGY_BRIDGE_MEMORY_LIMIT") or str(805_306_368))  # 768 MiB
_started = time.time()
_turns_total = 0
_errors_total = 0
_turn_latencies: list[float] = []
_RSS_PATH = "/proc/self/statm"
_child_pids_provider: Callable[[], list[int]] | None = None


def register_child_pids_provider(provider: Callable[[], list[int]] | None) -> None:
    """Register a callback returning active child worker PIDs for RSS accounting."""
    global _child_pids_provider
    _child_pids_provider = provider


def record_turn() -> None:
    global _turns_total
    _turns_total += 1


def record_error() -> None:
    global _errors_total
    _errors_total += 1


def record_latency(ms: float) -> None:
    _turn_latencies.append(ms)
    # Rotate at 100 entries — retain recent history without unbounded growth
    if len(_turn_latencies) > 100:
        _turn_latencies[:50] = []


def _read_statm_rss_bytes(path: str) -> int:
    try:
        with open(path) as f:
            parts = f.read().split()
            if len(parts) >= 2:
                return int(parts[1]) * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        pass
    return 0


def _read_rss_bytes() -> int:
    """Read total resident memory of daemon + registered persistent child workers."""
    total = _read_statm_rss_bytes(_RSS_PATH)
    if _child_pids_provider is not None:
        try:
            for pid in _child_pids_provider():
                if isinstance(pid, int) and pid > 0:
                    total += _read_statm_rss_bytes(f"/proc/{pid}/statm")
        except Exception:
            pass
    return total


def configure_memory_limit(limit_bytes: int) -> None:
    """Update the resident memory self-restart threshold from config."""
    global MEMORY_LIMIT_BYTES
    if limit_bytes > 0:
        MEMORY_LIMIT_BYTES = limit_bytes


def memory_healthy(limit_bytes: int | None = None) -> bool:
    """True if resident memory is below the self-restart threshold."""
    rss = _read_rss_bytes()
    limit = limit_bytes if limit_bytes is not None else MEMORY_LIMIT_BYTES
    return rss < limit


def _health_body() -> tuple[bytes, bool]:
    rss = _read_rss_bytes()
    healthy = rss < MEMORY_LIMIT_BYTES
    payload = json.dumps({
        "status": "ok" if healthy else "degraded",
        "uptime_seconds": time.time() - _started,
        "turns_total": _turns_total,
        "errors_total": _errors_total,
        "memory_rss_bytes": rss,
        "memory_limit_bytes": MEMORY_LIMIT_BYTES,
        "memory_healthy": healthy,
    }).encode()
    return payload, healthy


def _metrics_body() -> bytes:
    rss = _read_rss_bytes()
    lines = [
        "# HELP bridge_turns_total Total turns processed",
        "# TYPE bridge_turns_total counter",
        f"bridge_turns_total {_turns_total}",
        "# HELP bridge_errors_total Total turn errors",
        "# TYPE bridge_errors_total counter",
        f"bridge_errors_total {_errors_total}",
        "# HELP bridge_uptime_seconds Daemon uptime",
        "# TYPE bridge_uptime_seconds gauge",
        f"bridge_uptime_seconds {time.time() - _started:.1f}",
        "# HELP bridge_memory_rss_bytes Resident memory including active workers",
        "# TYPE bridge_memory_rss_bytes gauge",
        f"bridge_memory_rss_bytes {rss}",
        "# HELP bridge_active 1 if daemon is running",
        "# TYPE bridge_active gauge",
        "bridge_active 1",
    ]
    if _turn_latencies:
        avg = sum(_turn_latencies) / len(_turn_latencies)
        lines.extend([
            "# HELP bridge_turn_latency_ms_avg Average turn latency",
            "# TYPE bridge_turn_latency_ms_avg gauge",
            f"bridge_turn_latency_ms_avg {avg:.0f}",
        ])
    return "\n".join(lines).encode() + b"\n"


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    wait_closed = getattr(writer, "wait_closed", None)
    if callable(wait_closed):
        try:
            await wait_closed()
        except Exception:
            pass


async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        raw_req = await asyncio.wait_for(reader.readuntil(b"\r\n"), 5)
        req = raw_req.decode("utf-8", errors="replace").strip()
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, OSError):
        await _close_writer(writer)
        return

    parts = req.split(" ")
    raw_path = parts[1] if len(parts) >= 2 else "/"
    path = raw_path.split("?", 1)[0]

    # Drain headers
    try:
        while True:
            line = await asyncio.wait_for(reader.readuntil(b"\r\n"), 5)
            if line in (b"\r\n", b""):
                break
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, OSError):
        pass

    if path == "/metrics":
        body, ct, status = _metrics_body(), "text/plain; version=0.0.4", "200 OK"
    else:
        body, healthy = _health_body()
        ct = "application/json"
        status = "200 OK" if healthy else "503 Service Unavailable"

    resp = (f"HTTP/1.1 {status}\r\nContent-Type: {ct}\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode()
    try:
        writer.write(resp + body)
        await writer.drain()
    except OSError:
        pass
    finally:
        await _close_writer(writer)


async def start_server(host: str = HEALTH_HOST, port: int = HEALTH_PORT) -> asyncio.AbstractServer:
    return await asyncio.start_server(_handler, host, port)
