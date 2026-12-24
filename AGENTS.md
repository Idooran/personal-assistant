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
- **`bot/whatsapp_relay.py`** — `$0` relay mode (`BOT_AGENT_CLI=relay`): allowlisted WhatsApp chats → `GROK_WEBHOOK_URL`, plus authenticated localhost `POST /reply` and `GET /media/<id>`. Always-forward groups and name-triggered groups both work. Voice notes are forwarded only from `ALWAYS_JIDS`. Optional `WHATSAPP_RELAY_ALLOWED_SENDERS` restricts which phones / JIDs / LIDs are forwarded. See `guide/grok-relay.md`.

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
5. **Configure secrets (never commit!)**: Copy `bot/.env.example` to `/etc/assistant.env` (`chmod 600`), fill in the user's chosen LLM key (`ANTHROPIC_API_KEY` or `GEMINI_API_KEY` or `CURSOR_API_KEY`), `WHATSAPP_GROUPS`, `WHATSAPP_TRIGGER`, and any chosen optional integrations. For Grok Bot relay (`BOT_AGENT_CLI=relay`) follow `guide/grok-relay.md` instead of an LLM key.
6. **Start service**: Install `systemd/assistant.service` (includes `KillMode=mixed` and `TimeoutStopSec=35`), run `systemctl enable --now assistant`, and verify with a test message in WhatsApp.

## Eran Organic

`bot/eran_organic/` is an optional HTTP client for eranorgani.co.il (search, cart, delivery days, checkout review, place order). `bot/mcp_setup.py` registers the `eran-organic` server only when both `ERAN_ORGANIC_EMAIL` and `ERAN_ORGANIC_PASSWORD` are set, and only outside work-only mode. It is not on the tasks-only allow-list. The child process receives those env names through the mode-600 catalog; cookies go to `ERAN_ORGANIC_COOKIE_FILE` (default `/srv/secure/bot/eran-organic/cookies.json`, mode 600).

`eran_place_order` pays with the card already saved on the account. It raises unless `confirm` is true and `confirm_total_ils` equals the live checkout total. It does not take a card number. Weighed lines are flagged `estimate` on `eran_checkout_review`. The shop HTTP calls are not a separate token charge; the WhatsApp turn is still priced by `bot/cost_tracker.py`. Instructions: `skills/eran-organic/SKILL.md`. Setup: `guide/eran-organic.md`.

## Hard rules
- Never commit `.env`, `bot/data/`, credentials, JIDs, phone numbers, or personal PII.
- Always confirm with the user before placing paid orders, sending emails/messages to other people, or deleting Notion pages.
