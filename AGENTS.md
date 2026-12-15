# Assistant Setup Playbook (for Claude Code / Cursor / Antigravity)

You are helping a user deploy this private WhatsApp AI assistant on their Linux VM (or local machine).
If the user hasn't picked their features yet, start by following [`prompts/01-interactive-setup-prompt.md`](prompts/01-interactive-setup-prompt.md) — ask **one step at a time** in plain language and install **only** the modules they want.

## Architecture (already built in this repo)

- **`bot/whatsapp_only.py`** — Main entry point: WhatsApp listener + APScheduler + optional kindergarten photo loop (`bot/gan_photos.py`).
- **`bot/agent_runner.py`** — Multi-backend runner supporting `BOT_AGENT_CLI=antigravity` (Google Gemini SDK), `claude` (Claude Code), or `cursor-agent`, with lean system instructions, tool truncation, and exact token/cost accounting.
- **`bot/mcp_gateway.py`** — Lazy-loading MCP gateway so only 2 lightweight MCP servers start eagerly and domain MCPs load on demand (`mcp_load` / `mcp_call`).
- **`bot/channel_memory.py`** — Per-group persistent markdown memory (`bot/data/rules/*.md`) with automatic archiving.
- **`bot/cost_tracker.py` + `scripts/daily_cost_whatsapp.py`** — Per-action `💸 $0.0xx` cost footer on WhatsApp replies + $0 daily 21:00 budget watchdog (`$10/mo` target, `$20/mo` ceiling).
- **`bot/whatsapp_listener.py`** — Polls WhatsApp bridge SQLite DB, transcribes Hebrew/English voice notes via Gemini Flash (Whisper fallback), auto-resets heavy sessions, and sends clean human-readable errors.
- **`bot/notion_tasks.py` + `scripts/daily_tasks_whatsapp.py` + `scripts/task_due_whatsapp.py`** — Shared Notion Tasks database (`NOTION_TASKS_DATABASE_ID` only): Saturday 18:00 digest and due reminders, both deterministic ($0, no Gemini). Snoozes live in `bot/data/task_memory.json`.
- **`bot/tool_policy.py`** — Chats in `WHATSAPP_TASKS_ONLY_GROUPS` (JIDs) may use only task tools. The gateway, the self-MCP, and the Antigravity turn policy enforce that. The owner's private group is not in that list.

## Quick deploy steps (Linux VM)

1. **System packages** (Ubuntu 24.04, 2 vCPU, 2-4 GB RAM — see `guide/cloud.md`):
   ```bash
   sudo apt update && sudo apt install -y git python3 python3-venv python3-pip nodejs npm golang-go build-essential
   ```
2. **Clone this repo + WhatsApp bridge**:
   ```bash
   git clone https://github.com/urh/personal-assistant /opt/assistant
   git clone https://github.com/urh/whatsapp-mcp /opt/whatsapp-mcp
   ```
   Optional MCP repos (clone only what the user selects):
   - Shufersal: `https://github.com/urh/shufersal-mcp`
   - Wolt: `https://github.com/urh/wolt-mcp`
   - Maccabi Health: `https://github.com/urh/maccabi-health`
   - Ontopo (public): `https://github.com/erezd/ontopo-mcp`
   - Meitav Ordernet (public): `https://github.com/urh/ordernet-mcp`
   - Misalka Swiftness (public): `https://github.com/urh/swiftness-mcp`
3. **Python venv**:
   ```bash
   cd /opt/assistant
   python3 -m venv .venv
   .venv/bin/pip install -r bot/requirements.txt
   ```
4. **WhatsApp QR pairing**: Follow `guide/whatsapp.md`, build `whatsapp-client`, scan QR via WhatsApp -> Linked Devices, and install `systemd/whatsapp-bridge.service`.
5. **Configure secrets (never commit!)**: Copy `bot/.env.example` to `/etc/assistant.env` (`chmod 600`), fill in the user's chosen LLM key (`ANTHROPIC_API_KEY` or `GEMINI_API_KEY` or `CURSOR_API_KEY`), `WHATSAPP_GROUPS`, `WHATSAPP_TRIGGER`, and any chosen optional integrations.
6. **Start service**: Install `systemd/assistant.service` (includes `KillMode=mixed` and `TimeoutStopSec=35`), run `systemctl enable --now assistant`, and verify with a test message in WhatsApp.

## Hard rules
- Never commit `.env`, `bot/data/`, credentials, JIDs, phone numbers, or personal PII.
- Always confirm with the user before placing paid orders, sending emails/messages to other people, or deleting Notion pages. The Saturday task digest and due reminders posted to the configured family group are standing deliveries, not a new message to someone else. A tasks-only family chat cannot reach Gmail, shopping, or `schedule_task`; that lock is in code (`WHATSAPP_TASKS_ONLY_GROUPS`).
