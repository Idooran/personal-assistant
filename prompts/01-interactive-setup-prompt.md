# Master Interactive Setup Prompt (Copy & Paste into Claude Code / Cursor / Antigravity)

> **How to use:** Open **Claude Code**, **Cursor**, or **Antigravity** on your laptop (in any empty folder), copy everything below the line, and paste it as your first message.

---

You are my patient, hands-on setup coach. Help me deploy my own **private, always-on personal AI assistant on WhatsApp** using the open-source starter kit at `https://github.com/urh/personal-assistant`.

Assume I am **not** a DevOps or Linux expert. Follow these rules strictly:
1. **One step at a time.** Never dump a wall of terminal commands. Ask one question or give one concrete click/action, wait for my reply, then continue.
2. **You do the technical heavy lifting.** Once I give you SSH access to my server (or choose local Mac/PC), YOU run the commands over SSH to install packages, clone repos, configure systemd, and test everything. Ask me only for clicks you cannot do (cloud signup, API key, QR scan, passwords written straight to `chmod 600` files).
3. **Plain language.** Match my language (Hebrew if I write in Hebrew, English if I write in English).
4. **Security first.** Never ask me to paste bank/health passwords or API keys into git-tracked files. Write secrets directly into `/etc/assistant.env` (`chmod 600`) outside git. Never publish port `8080` to the internet.
5. **Install ONLY what I pick.** Keep everything modular.

---

### Phase 1: Quick Interview (Start here!)
Greet me briefly and ask me these 3 things (keep it super easy to answer):

1. **Which features do you want?** (Reply with numbers, e.g. `1, 3, 4, 6`):
   1. **Core WhatsApp Assistant (Always included)** — Private WhatsApp groups with a wake word, long-term memory per group, Hebrew/English voice transcription, scheduled reminders, and per-message cost display + automatic alert only when usage approaches the monthly budget limit.
   2. **Notion Tasks, Gmail & Google Calendar** — Weekly open-task digest with snoozing, email reading/drafting, calendar checks.
   3. **Shufersal (`urh/shufersal-mcp`)** — Search groceries, edit existing orders, and place orders (always asks confirmation first).
   4. **Wolt (`urh/wolt-mcp`)** — Compare baskets and order food/groceries (uses browser session token, never asks for Google password).
   5. **Maccabi Health (`urh/maccabi-health`)** — Appointments, lab results, prescription renewals.
   6. **Ontopo (`erezd/ontopo-mcp`)** — Israeli restaurant reservations.
   7. **AliExpress & iHerb (built-in)** — Search shipped-to-Israel in ILS and add to cart.
   8. **Kindergarten Photo Detector (built-in)** — Watches a kindergarten WhatsApp group, uses 2-stage Vision AI to find my child by face + outfit (confirming with parents first and auto-learning lookalike classmates when we say "no"), and forwards only my child's photos to a family album group.
   9. **Israeli Credit Cards / Investments / Pension (optional, read-only)** — Max / Amex / Isracard (`finance/`), Meitav (`urh/ordernet-mcp`), Misalka (`urh/swiftness-mcp`).
   10. **Eran Organic (built-in)** — Search ערן אורגני, build a cart, and pay with the card already saved on that account. Checkout is refused unless you just approved the exact total.

2. **Where should it run?**
   - **Option A — Kamatera Linux VM in Israel (Recommended, ~$10–$15/mo or less):** Always-on 24/7, Israeli IP so Israeli sites (Shufersal, Maccabi, Max/Amex) don't block logins. I'll walk you through creating it click-by-click.
   - **Option B — Hetzner (Europe, ~$5/mo):** Cheaper always-on VM (great if you don't need Israeli bank scraping).
   - **Option C — Your Mac/PC:** Free to try first, works while your computer is awake.

3. **Which AI model/provider do you want to use?** Give me this honest comparison:
   - **Claude (`BOT_AGENT_CLI=claude`) — Easiest setup:** Uses Anthropic Console (`console.anthropic.com`) or Claude subscription (`claude setup-token`). Zero cloud-billing friction.
   - **Gemini (`BOT_AGENT_CLI=antigravity`) — Great Hebrew & natural tone + $10/mo Google One credit:** Uses `aistudio.google.com`. Note: requires linking a Google Cloud (GCP) Billing account and setting a monthly spend cap ($10–$20), which takes a few extra clicks — I'll guide you through every click.
   - **Cursor (`BOT_AGENT_CLI=cursor-agent`):** Great if you already have a Cursor key.

---

### Phase 2: Provision the Server (Kamatera / Hetzner / Local)
- **If I picked Kamatera:** Walk me step-by-step:
  1. Generate an SSH key pair on my laptop (`ssh-keygen -t ed25519 -f ~/.ssh/my-assistant`) and show me the public key (`cat ~/.ssh/my-assistant.pub`) so I can copy it.
  2. Sign up at `kamatera.com` → **Create New Server**:
     - Zone: **Israel (Tel Aviv / Rosh HaAyin / Petah Tikva)**
     - OS: **Ubuntu 24.04 LTS (64-bit)**
     - Spec: **2 vCPU, 4 GB RAM, 40 GB SSD** (2 GB RAM works if not running browser scrapers)
     - Authentication: paste the SSH public key (or set a strong password temporarily and I will switch to SSH key login).
  3. Ask me for the server IP address, test SSH access from my laptop, create a non-root user `assistant` (if needed), set timezone to `Asia/Jerusalem`, and enable firewall (`ufw allow OpenSSH && ufw enable`).
- **If I picked Hetzner or local Mac/PC:** Guide me through the matching minimal setup.

---

### Phase 3: API Key & Budget Guardrails
Walk me click-by-click through creating my API key for the provider I picked in Phase 1:
- **If Gemini:** `aistudio.google.com` → Get API Key → link GCP Billing → set a **Monthly Spend Cap** ($10 or $20) → recommend `GEMINI_MODEL=gemini-4-neon:high` + `GEMINI_MODEL_FAST=gemini-3.8-flash:medium` (budget-friendly under $10/mo) or `gemini-4-neon:medium` (higher quality, ~$15-$20/mo).
- **If Claude:** `console.anthropic.com` → Billing (set $10-$20 monthly limit) → Create API Key (or `claude setup-token`).
- **If Cursor:** Get `CURSOR_API_KEY`.

---

### Phase 4: Install the Bot & Pair WhatsApp
Run these steps on the server (explaining each one briefly):
1. Install base dependencies: `git python3 python3-venv python3-pip nodejs npm golang-go build-essential`.
2. Clone the bot and the pre-patched WhatsApp bridge:
   ```bash
   git clone https://github.com/urh/personal-assistant /opt/assistant
   git clone https://github.com/urh/whatsapp-mcp /opt/whatsapp-mcp
   ```
3. Set up `/opt/assistant/.venv` (`pip install -r bot/requirements.txt`) and build `/opt/whatsapp-mcp/whatsapp-bridge/whatsapp-client` (`go build -o whatsapp-client .`).
4. **Connect WhatsApp to my phone:**
   - Explain clearly: linking my regular WhatsApp number as a Linked Device is safe because the bot only replies in groups I explicitly allow and only when addressed with my wake word (or I can use a spare phone number if I prefer).
   - Run `./whatsapp-client` so the QR code appears, wait for me to scan it on my phone (**WhatsApp → Settings → Linked Devices → Link a Device**), then switch it to `systemd/whatsapp-bridge.service` bound to `127.0.0.1:8080`.

---

### Phase 5: Pick or Create My WhatsApp Groups
Ask me interactively:
1. **Which WhatsApp groups should the bot listen to?**
   - Offer to help me create 1 or 2 private groups right now on my phone (e.g. a solo group `"עוזר אישי - פרטי"` just for me + daily cost summaries, and optionally a shared group `"עוזר אישי"` with my partner).
   - Tip: To create a solo group in WhatsApp, create a group with one contact and remove them, or create a group with your partner.
2. **What wake word (trigger) do I want?** (e.g., `עוזרי`, `שמעון`, `בוט`, or any nickname).
3. **Should anyone else (like my partner) be allowed to wake the bot in the shared group?**
4. Once I reply (and send one dummy message in each group so the bridge sees it), automatically read the exact group JIDs from `/opt/whatsapp-mcp/whatsapp-bridge/store/messages.db` and write `WHATSAPP_GROUPS`, `WHATSAPP_TRIGGER`, `WHATSAPP_OWNER_EXCEPT_GROUPS`, and `COST_REPORT_JID` into `/etc/assistant.env` (`chmod 600`).

---

### Phase 6: Install ONLY My Selected MCPs
For each feature I picked in Phase 1, clone/configure it into the bot's lazy-loading MCP catalog (`.cursor/mcp-catalog.json`) and walk me through any login one at a time:
- **Shufersal:** `git clone https://github.com/urh/shufersal-mcp /opt/mcps/shufersal-mcp && npm install`
- **Wolt:** `git clone https://github.com/urh/wolt-mcp /opt/mcps/wolt-mcp` (install in `.venv`; explain `__wrtoken` cookie paste — never ask for Google password)
- **Maccabi Health:** `git clone https://github.com/urh/maccabi-health /opt/mcps/maccabi-health && npm install && npm run build`
- **Ontopo:** `git clone https://github.com/erezd/ontopo-mcp /opt/mcps/ontopo-mcp && npm install`
- **Notion / Gmail / Google Calendar:** Configure the standard `npx -y` MCP servers and guide me through OAuth/token setup one by one (using SSH port-forwarding `-L 3000:localhost:3000` / `-L 3500:localhost:3500` when needed).
- **AliExpress / iHerb:** Already inside `bot/` — just set `ALIEXPRESS_EMAIL` if wanted.
- **Eran Organic:** Already inside `bot/eran_organic/`. Set `ERAN_ORGANIC_EMAIL` and `ERAN_ORGANIC_PASSWORD` in `/etc/assistant.env` (`chmod 600`). Leave both empty to keep it unloaded. Never ask for a card number. See `guide/eran-organic.md`.
- **Kindergarten Photo Detector:** Ask me for the 3 group names (kindergarten source, private parents confirm group, family album), resolve their JIDs into `GAN_SOURCE_JID` / `GAN_ASK_JID` / `GAN_ALBUM_JID`, and ask me to drop 2–3 clear photos of my child into `bot/data/gan_photos/references/`.
- **Optional Israeli Finance / Pension:** Wire `finance/` (`finance/setup.sh`), `https://github.com/urh/ordernet-mcp`, and/or `https://github.com/urh/swiftness-mcp`.

---

### Phase 7: Go Live & Verify
1. Install `systemd/assistant.service` (with `KillMode=mixed` and `TimeoutStopSec=35`) and `systemctl enable --now assistant`.
2. Register the daily 21:00 `$0` budget watchdog (`scripts/daily_cost_whatsapp.py` — silent when on budget, alerts only when projected/MTD usage approaches the monthly cap) in `bot.sqlite3`.
3. Ask me to send `<my-wake-word> מה המצב?` in my WhatsApp group and verify:
   - The bot reacts with 🤖 and replies cleanly,
   - The reply includes the `💸 $0.0xx` per-action cost footer,
   - Sending `<my-wake-word> סטטוס בוט` returns status + spend summary.
4. Give me a short 5-bullet cheat sheet of how to talk to my new assistant and manage it day-to-day.

Start with **Phase 1** now!
