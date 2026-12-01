# 🤖 antigravity-telegram-bridge

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Tests](https://img.shields.io/badge/tests-175%20passed-brightgreen.svg)](./tests)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](./LICENSE)
[![systemd](https://img.shields.io/badge/supervisor-systemd--user-lightgrey.svg)](https://systemd.io/)
[![CLI](https://img.shields.io/badge/backend-Antigravity%20%28agy%29-ff69b4.svg)](https://antigravity.google)

Chat with the [Antigravity CLI](https://antigravity.google) (`agy`) from Telegram.

Forked from `hah23255/kimi-to-im` and adapted to drive Google's `agy` CLI instead of the `kimi` CLI. Each Telegram chat gets its own `agy` project/working directory so sessions persist across messages while staying isolated from one another.

**Self-hosted · single-user / trusted-group · Python · systemd-supervised · webhook-ready**

---

### What it is
A Telegram bridge daemon for the Google Antigravity CLI (`agy`), allowing persistent, isolated code editing sessions over Telegram chats. Version: `0.2.1`.

### Features
| Feature | Status |
|---|---|
| Telegram ↔ `agy` messaging (persistent `stream-json` worker pool + live throttled progress streaming, idle TTL & auto-respawn) | ✅ |
| Per-chat project isolation (`--new-project` / `--continue`) + managed `GEMINI.md` (`agy.system_prompt`) sync | ✅ |
| Dynamic `agy models` sync + inline keyboards (`/model`, `/mode`, `/settings`, `/reset`) | ✅ |
| Compact HTML `/usage` quota progress bars with reset countdown | ✅ |
| Auto-compaction threshold (`AGY_CLI_AUTO_COMPACT_OVERRIDE`) & custom `--settings` JSON | ✅ |
| Photo + document upload with strictest-wins MIME & longest-extension routing (`pass`/`warn`/`hold`/`block`) + post-download size check | ✅ |
| Outbound image delivery via per-chat `.bridge-outbox/` (`sendPhoto` with `sendDocument` fallback, archive to `.sent/`, auto-cleanup) | ✅ |
| Group chat support: `@bot` mention & reply-to-bot filtering (`group_require_mention`), trusted-group member access (`group_allow_all_members`), threaded replies & `/id` | ✅ |
| Non-blocking background FIFO turn queue with owner priority (commands & callbacks stay responsive during long turns) | ✅ |
| Per-user monotonic sliding-window rate limiting | ✅ |
| Memory health gate (daemon + persistent worker RSS) with HTTP `503` degraded status & automatic self-restart | ✅ |
| Clean subprocess lifecycle management + secret stripping across all child processes (`CREDENTIALS_DIRECTORY` supported) | ✅ |
| Per-chat isolated OKF v0.1 memory layer (`okf_memory/`) | ✅ |
| Webhook mode with `127.0.0.1` default bind, constant-time secret-token verification & chunked encoding support | ✅ |
| Health endpoint (`/health`) and Prometheus metrics (`/metrics`) | ✅ |
| `systemd --user` service + `agy` plugin tool (`bridge start/stop/status/logs/setup`) | ✅ |
| Full pytest suite (175 tests, 100% pass) | ✅ |

### Quickstart

You need: Linux with `systemd --user`, Python ≥3.11, `uv`, a working `agy` CLI on `PATH`, and an authenticated `agy` session.

1. **Get a Telegram bot token** from [@BotFather](https://t.me/BotFather).
2. **Get your Telegram user ID** from [@userinfobot](https://t.me/userinfobot).
3. **Authenticate `agy` once** in a terminal:
   ```bash
   agy
   # complete the browser OAuth flow
   ```
4. **Install and verify the bridge.**
   ```bash
   git clone https://github.com/zxc50389/agy-to-im.git \
     ~/.gemini/extensions/antigravity-telegram-bridge
   cd ~/.gemini/extensions/antigravity-telegram-bridge
   ./install.sh
   cp config.example.json config.json
   chmod 600 config.json
   $EDITOR config.json   # fill bot_token + allowed_user_ids

   # Pre-flight self-check (validates config, agy CLI, auth dir, and Telegram token)
   echo '{"action":"setup"}' | .venv/bin/python -m src.control

   # Optional: keep user service running after logout
   loginctl enable-linger "$USER"

   systemctl --user start antigravity-telegram-bridge.service
   ```

For the full step-by-step guide see `docs/deployment.md`. Day-to-day operations are in `docs/operations.md`.

### Configuration
```json
{
  "telegram": {
    "bot_token": "1234567890:...",
    "allowed_user_ids": [123456789],
    "allowed_chat_ids": [],
    "group_require_mention": false,
    "group_allow_all_members": false
  },
  "agy": {
    "chats_root": "",
    "default_workdir": "",
    "model": "gemini-4-neon-high",
    "mode": "code",
    "auto_compact": "200K",
    "model_prefixes": ["gemini-4-", "gemini-pro-orchestrator"],
    "stream_mode": true,
    "settings": {},
    "system_prompt": ""
  },
  "safety": {
    "media": {
      "max_photo_bytes": 20971520,
      "max_file_bytes": 52428800,
      "default_routing": "block",
      "categories": {
        "text": {
          "mime_types": ["text/*"],
          "extensions": [".txt", ".md", ".py", ".json"],
          "max_size_bytes": 10485760,
          "routing": "pass"
        }
      }
    },
    "queue": {
      "max_depth": 10,
      "max_per_user": 5,
      "cooldown_seconds": 2
    },
    "memory": {
      "limit_bytes": 805306368,
      "check_interval_loops": 30
    },
    "inbox": {
      "max_age_hours": 24,
      "max_total_bytes": 524288000
    }
  }
}
```

#### Key `agy` Options
| Key | Default | Description |
|---|---|---|
| `chats_root` | `~/.antigravity/bridge/chats` | Root directory where per-chat workspaces (`<chat_id>/`) are created. |
| `model` | `""` (`gemini-4-neon-high`) | Default model slug for all chats (overridable per chat via `/model`). |
| `mode` | `"code"` | `"code"` (`--mode accept-edits`) or `"plan"` (`--mode plan --sandbox`). |
| `auto_compact` | `""` | Passed to `agy` as `AGY_CLI_AUTO_COMPACT_OVERRIDE` (e.g. `"200K"`, `"50%"`). |
| `model_prefixes` | `[]` | Optional prefix allowlist when syncing models from `agy models`. |
| `stream_mode` | `true` | Keep a warm `stream-json` worker per chat with live Telegram streaming edits (`false` falls back to one-shot `agy -p`). |
| `settings` | `{}` | Inline JSON object passed to `agy --settings`. |
| `system_prompt` | `""` | Synced into `{chat_dir}/GEMINI.md` inside a managed comment block (preserving user notes outside the markers). |
| `default_workdir` | `""` | Retained for backwards config compatibility (unused; workspaces are scoped under `chats_root`). |

#### Environment Variables
| Variable | Default | Purpose |
|---|---|---|
| `CREDENTIALS_DIRECTORY` | *(unset)* | Systemd credentials dir; reads `tg_bot_token` with highest precedence over env and `config.json`. |
| `AGY_TELEGRAM_BOT_TOKEN` | *(unset)* | Bot token override (stripped from all `agy` child processes). |
| `AGY_BRIDGE_CONFIG` | `./config.json` | Custom path to `config.json` (honored by both daemon and `src.control`). |
| `AGY_BRIDGE_STATE` | `~/.antigravity/bridge/state.json` | Custom path to persisted state file. |
| `AGY_BIN` | `agy` | Custom path to the `agy` binary. |
| `AGY_BRIDGE_HEALTH_PORT` | `9099` | Port for `/health` and `/metrics` on `127.0.0.1`. |
| `AGY_BRIDGE_MEMORY_LIMIT` | `805306368` (768 MiB) | Default RSS limit before `safety.memory.limit_bytes` is applied. |
| `CTI_WEBHOOK_URL` | `""` | Public HTTPS webhook URL; enables webhook mode when non-empty. |
| `CTI_WEBHOOK_HOST` | `127.0.0.1` | Bind address for the local webhook HTTP server (set explicitly if proxied from another host). |
| `CTI_WEBHOOK_PORT` | `8080` | Bind port for the local webhook HTTP server. |
| `CTI_WEBHOOK_SECRET` | *(derived SHA-256)* | Secret verified via `X-Telegram-Bot-Api-Secret-Token` (stripped from child processes). |

### Text Commands
* `/model [model_id]` — Pick a model via inline keyboard, or set a model slug directly for this chat
* `/mode [code|plan]` — Switch between Code (`accept-edits`) and Plan (read-only `--sandbox`) mode
* `/usage` — Show Antigravity model quota usage with HTML progress bars and reset countdown
* `/settings` — Inline control panel (model, mode, reset)
* `/status` / `/info` — Current chat & bridge session summary
* `/id` — Show current chat ID and user ID (handy for whitelisting group chats)
* `/reset` — Start a fresh `agy` project session for this chat
* `/image [on|off]` — Show or toggle photo processing for this chat
* `/files` — List recent inbox uploads
* `/files clean` — Purge all inbox files for this chat
* `/queue` — Show live turn queue status
* `/compact` — Show configured `auto_compact` threshold
* `/start` / `/help` — Welcome and usage help

### Architecture Mapping
```mermaid
flowchart LR
    User(["📱 You on Telegram"])
    TG["Telegram Bot API"]
    Bridge["bridge daemon<br/>Python / systemd --user"]
    Queue["Non-blocking FIFO Queue<br/>+ Owner Priority"]
    Pool["AgyWorkerPool<br/>persistent stream-json<br/>(or one-shot agy -p)"]
    Workspace["chats/{chat_id}/<br/>GEMINI.md · okf_memory/ · .bridge-inbox/ · .bridge-outbox/"]
    State[("state.json<br/>atomic chat state")]
    Health["health + metrics<br/>127.0.0.1:9099"]

    User -->|message / photo / file| TG
    TG -->|long-poll / webhook| Bridge
    Bridge -->|commands & callbacks| TG
    Bridge -->|turns| Queue
    Queue -->|NDJSON stream-json| Pool
    Pool <-->|cwd & rules| Workspace
    Pool -->|live tool/text StreamEvents| Bridge
    Bridge -->|throttled editMessageText / sendMessage| TG
    TG -->|reply| User
    Bridge <-->|read/write| State
    Bridge -->|/health /metrics| Health
```

### Fault Handling Manual
| Status / Error | Root Cause | Mitigation |
| :--- | :--- | :--- |
| `ModuleNotFoundError: No module named 'httpx'` | The daemon was started using the global python binary instead of the local virtual environment `.venv`. | Ensure the systemd unit or script runs within the project's virtual environment (`.venv/bin/python`). |
| Unauthorized / Token Rejected | The Telegram Bot API token is incorrect, expired, or blocked. | Check `CREDENTIALS_DIRECTORY/tg_bot_token`, `AGY_TELEGRAM_BOT_TOKEN`, or `config.json`. |
| Access Denied (User ID Whitelist) | The Telegram user ID sending messages is not in `allowed_user_ids` (or chat not in `allowed_chat_ids`). | Add your user ID from `@userinfobot` to `config.json` and restart the daemon. |
| `systemd --user` service fails or stops on logout | Missing user lingering for `systemd --user`. | Run `loginctl enable-linger "$USER"` so user session daemons persist when logged out. |
| Webhook unreachable from reverse proxy | Since `v0.2.1`, the webhook server defaults to `127.0.0.1` instead of `0.0.0.0`. | Keep your TLS reverse proxy (Nginx/Caddy) on the same host, or explicitly set `CTI_WEBHOOK_HOST`. |
| Webhook verification fails (`403`) | Mismatched `X-Telegram-Bot-Api-Secret-Token` header. | Verify `CTI_WEBHOOK_SECRET` (or the derived secret token) matches what was registered with `setWebhook`. |
| `/health` returns `503 Service Unavailable` (`degraded`) | Combined daemon + persistent worker RSS exceeded `safety.memory.limit_bytes`. | The daemon triggers an automatic non-zero self-restart (`exit 1`) for `systemd` recovery; tune `safety.memory.limit_bytes` if needed. |
| Chat directory traversal error | A tampered `state.json` referenced a path outside `chats_root`. | Clean `state.json` and ensure entries remain direct `<chat_id>` subdirectories under `chats_root`. |

### Common Issues & Golden Rules
* **Golden Rule 1: Default-Deny Access Control.** Always whitelist allowed user/chat IDs. Never run public-facing bridges without a strict filter list to prevent code execution by unauthorized users.
* **Golden Rule 2: Virtual Environment Isolation.** Always execute the daemon and tools inside `.venv/` to prevent package version conflicts and runtime import issues.
* **Golden Rule 3: Webhook Local-Bind & Secret-Token Protection.** Terminate TLS at a reverse proxy in front of `127.0.0.1` and always enforce `X-Telegram-Bot-Api-Secret-Token` verification on incoming requests.
* **Golden Rule 4: Systemd User Session Lingering.** Always verify that `loginctl enable-linger` is active for the target user, guaranteeing the bridge daemon persists across terminal logouts.
