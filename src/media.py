"""Media handling — photo download, file upload, inbox management."""
from __future__ import annotations

import fnmatch
import logging
import re
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.config import InboxConfig, CategoryConfig
    from src.telegram import TelegramClient

LOG = logging.getLogger("antigravity_telegram_bridge")
INBOX_DIR_NAME = ".bridge-inbox"
OUTBOX_DIR_NAME = ".bridge-outbox"
OUTBOX_SENT_DIR_NAME = ".sent"
OUTBOX_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
TELEGRAM_PHOTO_MAX_BYTES = 10 * 1024 * 1024
TELEGRAM_DOCUMENT_MAX_BYTES = 50 * 1024 * 1024
MAX_OUTBOX_FILES_PER_TURN = 10
_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._\-]+")
_ROUTING_STRICTNESS: dict[str, int] = {
    "pass": 0,
    "warn": 1,
    "hold": 2,
    "block": 3,
}


def _sanitize_filename(filename: str) -> str:
    """Strip path segments and unsafe characters so writes stay inside inbox."""
    base = Path(filename.replace("\\", "/")).name
    base = _SAFE_NAME_RE.sub("_", base).strip("._")
    if not base:
        return "file"
    return base[:180]


# ── Legacy helpers (kept for backward compat during migration) ────────────

async def download_photo(tg: "TelegramClient", file_id: str) -> bytes:
    return await tg.get_file(file_id)


async def download_document(tg: "TelegramClient", file_id: str) -> bytes:
    return await tg.get_file(file_id)


def save_to_inbox(workdir: str, filename: str, data: bytes, max_total_bytes: int = 524_288_000) -> Path:
    """Save file to inbox, enforcing total size cap by purging oldest files first."""
    if len(data) > max_total_bytes:
        raise ValueError(f"file size {len(data)} exceeds inbox cap {max_total_bytes}")
    inbox = Path(workdir) / INBOX_DIR_NAME
    inbox.mkdir(parents=True, exist_ok=True)
    # Enforce total size cap (only inspect regular files)
    files = sorted(
        (f for f in inbox.iterdir() if f.is_file()),
        key=lambda f: f.stat().st_mtime,
    )
    total = sum(f.stat().st_size for f in files)
    while total + len(data) > max_total_bytes and files:
        oldest = files.pop(0)
        total -= oldest.stat().st_size
        oldest.unlink(missing_ok=True)
    ts = int(time.time())
    nonce = secrets.token_hex(3)
    safe_name = _sanitize_filename(filename)
    dest = inbox / f"{ts}_{nonce}_{safe_name}"
    dest.resolve().relative_to(inbox.resolve())
    dest.write_bytes(data)
    return dest


def clean_inbox(workdir: str, max_age_hours: int = 24) -> int:
    inbox = Path(workdir) / INBOX_DIR_NAME
    if not inbox.exists():
        return 0
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    for f in inbox.iterdir():
        if f.is_file() and (max_age_hours <= 0 or f.stat().st_mtime < cutoff):
            f.unlink(missing_ok=True)
            removed += 1
    return removed


def list_inbox(workdir: str, limit: int = 5) -> list[str]:
    inbox = Path(workdir) / INBOX_DIR_NAME
    if not inbox.exists():
        return []
    files = sorted(
        (f for f in inbox.iterdir() if f.is_file()),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    result: list[str] = []
    for f in files[:limit]:
        size = f.stat().st_size
        sz = f"{size}B" if size < 1024 else f"{size//1024}K"
        result.append(f"{f.name} ({sz})")
    return result


# ── Phase 1: File Classification ──────────────────────────────────────────

def _normalize_mime(mime: str) -> str:
    return (mime or "").split(";", 1)[0].strip().lower()


def _mime_matches(actual: str, pattern: str) -> bool:
    """Match MIME types with glob-style wildcards.
    'text/plain' matches 'text/*'.
    'application/vnd.*' matches any vendor-specific MIME.
    """
    actual_norm = _normalize_mime(actual)
    pattern_norm = _normalize_mime(pattern)
    if not actual_norm or not pattern_norm:
        return False
    if pattern_norm == actual_norm:
        return True
    if pattern_norm.endswith("/*"):
        prefix = pattern_norm[:-1]
        return actual_norm.startswith(prefix)
    if "*" in pattern_norm:
        return fnmatch.fnmatch(actual_norm, pattern_norm)
    return False


def _classify_by_mime(mime: str, categories: dict[str, "CategoryConfig"]) -> tuple[str, "CategoryConfig"] | None:
    """Return (category_name, CategoryConfig) if mime matches a category, else None."""
    norm = _normalize_mime(mime)
    if not norm:
        return None
    best: tuple[int, str, "CategoryConfig"] | None = None
    for cat_name, cat_cfg in categories.items():
        for pattern in cat_cfg.mime_types:
            if _mime_matches(norm, pattern):
                rank = _ROUTING_STRICTNESS.get(cat_cfg.routing, 3)
                if best is None or rank > best[0]:
                    best = (rank, cat_name, cat_cfg)
                break
    return (best[1], best[2]) if best is not None else None


def _classify_by_extension(filename: str, categories: dict[str, "CategoryConfig"]) -> tuple[str, "CategoryConfig"] | None:
    """Return (category_name, CategoryConfig) if extension matches, longest-match-first."""
    name = Path(str(filename or "")).name.lower()
    if not name or "." not in name:
        return None
    best: tuple[int, int, str, "CategoryConfig"] | None = None
    for cat_name, cat_cfg in categories.items():
        for raw_ext in cat_cfg.extensions:
            ext = raw_ext.strip().lower()
            if not ext:
                continue
            if not ext.startswith("."):
                ext = "." + ext
            if name.endswith(ext) and len(name) > len(ext):
                rank = _ROUTING_STRICTNESS.get(cat_cfg.routing, 3)
                cand = (len(ext), rank, cat_name, cat_cfg)
                if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                    best = cand
    return (best[2], best[3]) if best is not None else None


def classify_file(
    mime: str,
    filename: str,
    file_size: int,
    categories: dict[str, "CategoryConfig"],
    default_routing: str = "block",
    max_file_bytes: int | None = None,
) -> tuple[str, str, str]:
    """Classify a file and return (category, routing, reason).

    Evaluates both MIME and extension matches and enforces the stricter routing
    (block > hold > warn > pass) so a generic MIME (e.g. text/plain) cannot
    bypass a blocked extension (e.g. .sh).
    """
    mime_match = _classify_by_mime(mime, categories)
    ext_match = _classify_by_extension(filename, categories)

    matches = [m for m in (mime_match, ext_match) if m is not None]
    if matches:
        # Pick the strictest routing among MIME and extension matches.
        cat_name, cat_cfg = max(
            matches,
            key=lambda m: _ROUTING_STRICTNESS.get(m[1].routing, 3),
        )
        size_limit = min(m[1].max_size_bytes for m in matches)
        if max_file_bytes is not None:
            size_limit = min(size_limit, max_file_bytes)
        if file_size > size_limit:
            return cat_name, "block", f"exceeds {max(1, size_limit // 1_048_576)}MB limit"
        routing = cat_cfg.routing if cat_cfg.routing in _ROUTING_STRICTNESS else "block"
        return cat_name, routing, ""

    if max_file_bytes is not None and file_size > max_file_bytes:
        return "unknown", "block", f"exceeds {max(1, max_file_bytes // 1_048_576)}MB limit"
    fallback = default_routing if default_routing in _ROUTING_STRICTNESS else "block"
    return "unknown", fallback, ""


# ── Phase 2: Routing Actions ──────────────────────────────────────────────

async def _safe_download(tg: "TelegramClient", file_id: str, chat_id: int, fname: str) -> bytes | None:
    """Download file with user-facing error on failure. Returns None if failed."""
    try:
        return await tg.get_file(file_id)
    except Exception as exc:
        await tg.send_message(chat_id, f"⚠️ Download failed for {fname}: {exc}")
        return None


async def _route_block(tg: "TelegramClient", chat_id: int, fname: str, category: str, reason: str = "") -> None:
    """Notify user that file was blocked."""
    msg = f"⛔ Blocked: {fname}"
    if category != "unknown":
        msg += f" ({category})"
    if reason:
        msg += f" — {reason}"
    await tg.send_message(chat_id, msg)


async def _route_save_and_prompt(
    routing: str,
    tg: "TelegramClient",
    chat_id: int,
    file_id: str,
    fname: str,
    category: str,
    workdir: str,
    inbox_cfg: "InboxConfig",
    *,
    mime: str = "",
    categories: dict[str, "CategoryConfig"] | None = None,
    default_routing: str = "block",
    max_file_bytes: int | None = None,
) -> str | None:
    """Execute routing action. Returns prompt fragment or None.

    pass  → save + include in prompt (no notification)
    warn  → save + include + warning notification
    hold  → save + notify + text-only prompt (returns None)
    """
    data = await _safe_download(tg, file_id, chat_id, fname)
    if data is None:
        return None

    # Re-validate actual downloaded byte size in case Telegram omitted file_size metadata.
    if categories is not None or max_file_bytes is not None:
        post_cat, post_routing, post_reason = classify_file(
            mime,
            fname,
            len(data),
            categories or {},
            default_routing,
            max_file_bytes=max_file_bytes,
        )
        if post_routing == "block":
            await _route_block(tg, chat_id, fname, post_cat, post_reason)
            return None

    try:
        path = save_to_inbox(workdir, fname, data, inbox_cfg.max_total_bytes)
    except ValueError as exc:
        await _route_block(tg, chat_id, fname, category, str(exc))
        return None

    size_kb = len(data) // 1024
    if routing == "pass":
        return f"[File: {path} — {size_kb}KB]"
    elif routing == "warn":
        await tg.send_message(chat_id, f"⚠️ Accepted with caution: {fname} ({category})")
        return f"[File ({category}): {path} — {size_kb}KB]"
    elif routing == "hold":
        await tg.send_message(chat_id, f"📎 {fname} ({size_kb}KB) saved to inbox. Not processed this turn.")
        return None
    return None


# ── Phase 3: Unified Prompt Builder ───────────────────────────────────────

async def _ingest_photo(
    photo_sizes: list[dict[str, Any]],
    *,
    tg: Any,
    chat_id: int,
    wd: str,
    cfg: Any,
    label: str = "Photo",
) -> str | None:
    valid_photos = [p for p in photo_sizes if isinstance(p, dict) and p.get("file_id")]
    if not valid_photos:
        return None
    largest = max(valid_photos, key=lambda p: int(p.get("file_size") or 0))
    fsize = int(largest.get("file_size") or 0)
    if fsize > cfg.safety.media.max_photo_bytes:
        await tg.send_message(chat_id, "📸 Photo too large")
        return None
    data = await _safe_download(tg, str(largest["file_id"]), chat_id, "photo.jpg")
    if data is None:
        return None
    if len(data) > cfg.safety.media.max_photo_bytes:
        await tg.send_message(chat_id, "📸 Photo too large")
        return None
    try:
        path = save_to_inbox(
            wd,
            f"photo_{str(largest['file_id'])[:12]}.jpg",
            data,
            cfg.safety.inbox.max_total_bytes,
        )
        return f"[{label}: {path} — {len(data)//1024}KB]"
    except ValueError:
        await tg.send_message(chat_id, "📸 Photo too large")
        return None


async def _ingest_document(
    doc: dict[str, Any],
    *,
    tg: Any,
    chat_id: int,
    wd: str,
    cfg: Any,
    label_prefix: str = "",
) -> str | None:
    file_id = doc.get("file_id")
    fname = str(doc.get("file_name") or "unknown")
    mime = str(doc.get("mime_type") or "")
    try:
        fsize = int(doc.get("file_size") or 0)
    except (TypeError, ValueError):
        fsize = 0

    category, routing, reason = classify_file(
        mime, fname, fsize,
        cfg.safety.media.categories,
        cfg.safety.media.default_routing,
        max_file_bytes=cfg.safety.media.max_file_bytes,
    )

    if routing == "block" or not file_id:
        await _route_block(tg, chat_id, fname, category, reason)
        return None
    if routing in ("pass", "warn", "hold"):
        prompt = await _route_save_and_prompt(
            routing, tg, chat_id, str(file_id),
            fname, category, wd, cfg.safety.inbox,
            mime=mime,
            categories=cfg.safety.media.categories,
            default_routing=cfg.safety.media.default_routing,
            max_file_bytes=cfg.safety.media.max_file_bytes,
        )
        if prompt and label_prefix and prompt.startswith("["):
            return f"[{label_prefix} {prompt[1:]}"
        return prompt
    return None


async def build_media_prompt(
    msg, tg, state, cfg,
) -> str | None:
    """Build prompt from text + routed media (including replied-to media). Returns None if all content blocked."""
    parts = [msg.text] if msg.text else []
    wd = state.chat_dir

    if msg.photo and state.photo_enabled:
        frag = await _ingest_photo(msg.photo, tg=tg, chat_id=msg.chat_id, wd=wd, cfg=cfg, label="Photo")
        if frag:
            parts.append(frag)

    if msg.document and isinstance(msg.document, dict):
        frag = await _ingest_document(msg.document, tg=tg, chat_id=msg.chat_id, wd=wd, cfg=cfg)
        if frag:
            parts.append(frag)

    reply_photo = getattr(msg, "reply_photo", None)
    if reply_photo and state.photo_enabled:
        frag = await _ingest_photo(
            reply_photo, tg=tg, chat_id=msg.chat_id, wd=wd, cfg=cfg, label="Replied Photo"
        )
        if frag:
            parts.append(frag)

    reply_doc = getattr(msg, "reply_document", None)
    if reply_doc and isinstance(reply_doc, dict):
        frag = await _ingest_document(
            reply_doc, tg=tg, chat_id=msg.chat_id, wd=wd, cfg=cfg, label_prefix="Replied"
        )
        if frag:
            parts.append(frag)

    return " ".join(parts) if parts else None


# ── Phase 4: Outbound Image Dispatch (.bridge-outbox/) ────────────────────


def collect_outbox_images(
    workdir: str,
    *,
    max_files: int = MAX_OUTBOX_FILES_PER_TURN,
) -> list[Path]:
    """Return pending regular image files inside ``{workdir}/.bridge-outbox/``."""
    outbox = Path(workdir) / OUTBOX_DIR_NAME
    if not outbox.exists() or outbox.is_symlink() or not outbox.is_dir():
        return []
    outbox_resolved = outbox.resolve()
    candidates: list[tuple[float, str, Path]] = []
    for entry in outbox.iterdir():
        if entry.name.startswith("."):
            continue
        if entry.is_symlink() or not entry.is_file():
            LOG.warning("skipping non-regular outbox entry: %s", entry)
            continue
        if entry.suffix.lower() not in OUTBOX_IMAGE_EXTENSIONS:
            continue
        try:
            resolved = entry.resolve()
            resolved.relative_to(outbox_resolved)
            st = entry.stat()
        except (OSError, ValueError):
            LOG.warning("skipping unsafe outbox entry: %s", entry)
            continue
        if st.st_size <= 0 or st.st_size > TELEGRAM_DOCUMENT_MAX_BYTES:
            LOG.warning("skipping outbox image with invalid size (%dB): %s", st.st_size, entry.name)
            continue
        candidates.append((st.st_mtime, entry.name, entry))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in candidates[:max_files]]


def mark_outbox_sent(path: Path) -> Path:
    """Archive a sent outbox file into ``.bridge-outbox/.sent/`` to prevent duplicate sends."""
    sent_dir = path.parent / OUTBOX_SENT_DIR_NAME
    sent_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    nonce = secrets.token_hex(3)
    safe_name = _sanitize_filename(path.name)
    dest = sent_dir / f"{ts}_{nonce}_{safe_name}"
    dest.resolve().relative_to(sent_dir.resolve())
    path.replace(dest)
    return dest


def archive_pending_outbox(workdir: str) -> int:
    """Archive any leftover pending outbox images so failed/stale turns cannot leak into later turns."""
    outbox = Path(workdir) / OUTBOX_DIR_NAME
    if not outbox.exists() or outbox.is_symlink() or not outbox.is_dir():
        return 0
    outbox_resolved = outbox.resolve()
    archived = 0
    for entry in list(outbox.iterdir()):
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_file():
            continue
        if entry.suffix.lower() not in OUTBOX_IMAGE_EXTENSIONS:
            continue
        try:
            entry.resolve().relative_to(outbox_resolved)
            mark_outbox_sent(entry)
            archived += 1
        except (OSError, ValueError):
            continue
    return archived


def clean_outbox(workdir: str, max_age_hours: int = 24) -> int:
    """Purge expired files from ``.bridge-outbox/.sent/`` (and pending files if max_age_hours <= 0)."""
    outbox = Path(workdir) / OUTBOX_DIR_NAME
    if not outbox.exists() or outbox.is_symlink() or not outbox.is_dir():
        return 0
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    targets = [outbox / OUTBOX_SENT_DIR_NAME]
    if max_age_hours <= 0:
        targets.append(outbox)
    for folder in targets:
        if not folder.exists() or folder.is_symlink() or not folder.is_dir():
            continue
        for f in folder.iterdir():
            if f.is_symlink() or not f.is_file():
                continue
            try:
                if max_age_hours <= 0 or f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
    return removed


async def dispatch_outbox_images(
    tg: Any,
    chat_id: int,
    workdir: str,
    *,
    max_files: int = MAX_OUTBOX_FILES_PER_TURN,
    reply_to_message_id: int | None = None,
) -> list[Path]:
    """Send pending images from ``.bridge-outbox/`` to Telegram and archive sent files."""
    files = collect_outbox_images(workdir, max_files=max_files)
    if not files:
        return []
    has_photo = hasattr(tg, "send_photo")
    has_doc = hasattr(tg, "send_document")
    if not has_photo and not has_doc:
        return []

    if hasattr(tg, "send_chat_action"):
        try:
            await tg.send_chat_action(chat_id, "upload_photo")
        except Exception:
            pass

    sent: list[Path] = []
    for path in files:
        try:
            data = path.read_bytes()
        except OSError as exc:
            LOG.warning("failed reading outbox image %s: %s", path, exc)
            continue
        if not data or len(data) > TELEGRAM_DOCUMENT_MAX_BYTES:
            continue

        use_photo = (
            has_photo
            and path.suffix.lower() != ".gif"
            and len(data) <= TELEGRAM_PHOTO_MAX_BYTES
        )
        photo_kw: dict[str, Any] = {"filename": path.name}
        doc_kw: dict[str, Any] = {"filename": path.name}
        if reply_to_message_id is not None:
            import inspect

            for fn, kw_dict in ((getattr(tg, "send_photo", None), photo_kw), (getattr(tg, "send_document", None), doc_kw)):
                if fn is not None:
                    try:
                        sig = inspect.signature(fn)
                        if "reply_to_message_id" in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                        ):
                            kw_dict["reply_to_message_id"] = reply_to_message_id
                    except (TypeError, ValueError):
                        pass
        try:
            if use_photo:
                try:
                    await tg.send_photo(chat_id, data, **photo_kw)
                except Exception as photo_err:
                    if has_doc:
                        LOG.warning(
                            "sendPhoto failed for %s (%s); falling back to sendDocument",
                            path.name, photo_err,
                        )
                        await tg.send_document(chat_id, data, **doc_kw)
                    else:
                        raise
            elif has_doc:
                await tg.send_document(chat_id, data, **doc_kw)
            else:
                continue
        except Exception as exc:
            LOG.error("failed sending outbox image %s chat=%s: %s", path.name, chat_id, exc)
            if hasattr(tg, "send_message"):
                try:
                    await tg.send_message(chat_id, f"⚠️ Failed to send image {path.name}: {exc}")
                except Exception:
                    pass
            continue

        try:
            archived = mark_outbox_sent(path)
            sent.append(archived)
        except OSError as exc:
            LOG.warning("failed archiving sent outbox image %s: %s", path, exc)
            sent.append(path)
    return sent
