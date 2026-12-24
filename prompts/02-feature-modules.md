# Modular Feature Add-On Prompts

Already have a working WhatsApp AI assistant and just want to add one specific capability? Paste the relevant prompt below into Claude Code / Cursor / Antigravity inside your assistant repo.

---

## 1. Kindergarten Photo Detector (2-Stage Vision + Auto-Learning)

```text
Add a kindergarten photo detector loop to my WhatsApp assistant with these exact behaviors:
1. Watch a source WhatsApp group (configured via env `GAN_SOURCE_JID`) for new images. Wait until a burst has been quiet for 4 minutes (`GAN_QUIET_SEC=240`) so all photos from one upload arrive together.
2. Download the burst photos locally, apply EXIF orientation (`ImageOps.exif_transpose`) so rotated phone photos are upright, and run a 2-stage multimodal Vision pipeline:
   - Stage 1 (cheap/fast model, e.g. Gemini Flash): screen batches of 15 resized thumbnails (576px) sequentially with a 2.5s delay between batches (to avoid 429 burst limits). Compare against `references/` (confirmed photos of my child) and `not_child/` (known lookalike classmates). If no children appear in the burst (e.g. flyers/invitations), skip silently and advance the watermark.
   - Stage 2 (high-accuracy model): verify shortlisted candidate photos at 1024px against `references/` and `not_child/`. Group all photos of the same child in today's burst by face + today's outfit.
3. Ask ONLY in a private parents group (`GAN_ASK_JID`) — NEVER forward directly to the extended family album (`GAN_ALBUM_JID`) without human confirmation:
   - If high confidence: send 1 clear photo + short outfit description and ask yes/no.
   - If unsure: send 2-4 distinct candidate children and ask which number is our child.
4. Handle parent replies in `GAN_ASK_JID`:
   - On "yes" (or a chosen number): run a same-child expansion pass across the burst folder and forward all matching photos to `GAN_ALBUM_JID` (deduplicating already-forwarded IDs).
   - On "no" to a single-child guess: automatically save that rejected photo into `not_child/` so future bursts reject that lookalike classmate, and fall back to any other candidates.
5. On transient 429/503 API errors, defer and retry on the next poll instead of falling back to random photos. Log token usage and USD cost to our cost tracker.

Before writing code, ask me for: (a) my child's name, (b) the 3 WhatsApp group names (kindergarten, parents-confirm, family-album), and (c) 2-3 clear reference photos of my child.
```

---

## 2. Israeli Expenses & Credit Card Tracker (Max / Amex / Isracard)

```text
Add an Israeli credit-card & expense tracking module to my assistant:
1. Use `israeli-bank-scrapers` (Node.js) to scrape my cards (ask me which of Max, Amex, Isracard, Visa Cal I use — never ask me to paste passwords into git; store them in a `chmod 600` local env file).
2. Store deduplicated transactions in a local SQLite cache (`data/finance_cache.sqlite`) with merchant, amount, billing date, installment info, and category.
3. Expose a read-only MCP tool so I can ask in WhatsApp "how much did I spend this month?" or "why did Max jump?" and get instant SQLite answers without re-scraping every time.
4. Add a daily/weekly scheduled Python script ($0 LLM cost) that scrapes fresh charges, updates the SQLite cache, and sends a concise WhatsApp summary with month-to-date spend, next billing cycle total per card, and unusual/large charges.
5. If on Linux, optionally sandbox the scraper behind a dedicated low-privilege user + Squid domain allowlist so bank credentials can only talk to bank domains.

Ask me which cards I have and whether I want the Linux sandbox before starting.
```

---

## 3. Israeli Shopping, Food & Health MCP Pack

```text
Help me connect the following daily-errand integrations to my assistant's lazy-loading MCP gateway (load on demand, never at startup). Ask me which ones I want and walk me through auth one by one:
- **Maccabi Health** (appointments, lab results, prescriptions): install `https://github.com/orenyomtov/maccabi-health`
- **Ontopo** (Israeli restaurant reservations): install `https://github.com/erezd/ontopo-mcp`
- **Shufersal** (grocery cart + editing existing orders): wire local Shufersal MCP + add a skill rule that NEVER clicks checkout/pay without my explicit confirmation of the exact total.
- **Wolt** (food & quick groceries): wire Wolt MCP + never ask for my Google password (use session cookie/token stored in `chmod 600` file) and confirm exact total before ordering.
- **AliExpress / iHerb**: cart search & add-to-cart helper preferring free shipping to Israel and showing prices in ILS.
- **Eran Organic** (ערן אורגני produce): built in at `bot/eran_organic/`. Set `ERAN_ORGANIC_EMAIL` and `ERAN_ORGANIC_PASSWORD`. Pay only with the card already saved on the account, and only after an explicit yes to the exact checkout total.

For every integration I pick, add a short 1-line pointer to the system prompt (do NOT dump full docs into the system prompt) and put detailed instructions in `.cursor/skills/<name>/SKILL.md` so tokens stay low.
```

---

## 4. Per-Action Cost Footer + Daily Budget Watchdog

```text
Add accurate LLM cost tracking and budget protection to my assistant:
1. Create a `cost_tracker.py` module with per-1M-token pricing (uncached input, cached input, output + thinking tokens) for my LLM models.
2. After every agent turn (and every vision/background API call), extract real token counts from the SDK/API response, compute the USD cost, and append a JSON line to `data/agent_runs.jsonl`.
3. Append a compact 1-line footer to every WhatsApp reply showing that action's exact cost and tokens (e.g. `💸 $0.012 (9.2K in · 75% cache · 650 out · model)`).
4. Add a $0 scheduled Python script running daily at 21:00 that sends a summary to my private solo WhatsApp group: today's spend, 7-day average, projected monthly spend, top 3 costliest actions, and — whenever projected spend exceeds my monthly target (default $10/mo = $0.33/day, hard ceiling $20/mo) — automatically diagnoses what caused the spend (model tier, thinking tokens, heavy sessions, or vision scans) and recommends concrete optimizations.

Ask me what my monthly target and hard ceiling are before configuring the schedule.
```

---

## 5. Notion Tasks + Smart Weekly Reminder + Snoozes

```text
Connect my personal Notion workspace (`@notionhq/notion-mcp-server`) and add a proactive weekly task digest:
1. Guide me to create an internal Notion integration token, share only my "Tasks" page/database with it, and store the token in a `chmod 600` env file.
2. Add a scheduled Saturday 18:00 script ($0 LLM cost when deterministic, or lightweight summary) that reads open Notion tasks, skips any snoozed items (stored in `data/task_memory.json`), and sends a clean WhatsApp list highlighting ONLY tasks the assistant can actually execute for me (booking appointments, renewing prescriptions, grocery orders, drafting emails, calendar/travel checks — never offering physical chores).
3. Add `snooze_task(title_or_number, until=YYYY-MM-DD)` and `unsnooze_task(...)` tools to my self-MCP so I can reply "snooze #3 until next month" directly in WhatsApp.
```
