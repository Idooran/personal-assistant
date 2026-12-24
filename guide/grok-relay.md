# Grok Bot WhatsApp relay ($0 AI cost)

This mode turns the assistant process into a WhatsApp pipe. It does not call Gemini, Claude, or Cursor. Matching messages are POSTed to your Grok Bot webhook. Grok Bot answers by calling a local authenticated `/reply` endpoint, which sends through the existing WhatsApp bridge. Voice notes in always-forward groups are downloaded on the VM and exposed at authenticated `GET /media/<media_id>` so Grok Bot can fetch and transcribe them; the VM still spends `$0` on AI.

The WhatsApp listener still needs the local `whatsapp-mcp` bridge (`guide/whatsapp.md`). systemd still starts `python -m bot.whatsapp_only`; relay mode is selected with `BOT_AGENT_CLI=relay`.

## Environment

Put these in `/etc/assistant.env` (`chmod 600`) or `bot/.env`. Use your own values. Do not commit them.

```bash
BOT_AGENT_CLI=relay

# Hard allowlist of chat/group JIDs. Anything else is ignored inbound and
# rejected on POST /reply.
WHATSAPP_RELAY_ALLOWED_JIDS=120000000000000001@g.us,120000000000000002@g.us

# Subset of the allowlist. Every message in these chats is forwarded.
# Use this for a dedicated assistant group.
WHATSAPP_RELAY_ALWAYS_JIDS=120000000000000001@g.us

# For allowlisted chats that are NOT in ALWAYS_JIDS, only forward a message
# when it invokes one of these names (English or Hebrew, any case).
# Leading name, @mention, or the name as a whole word all count.
# Leave empty to forward every allowlisted message.
WHATSAPP_RELAY_TRIGGER_NAMES=Grok,גרוק

# Optional sender allowlist. Leave unset or empty to keep today's behavior:
# every sender in an allowlisted chat is eligible. When set, only these
# phones / JIDs / LIDs are forwarded. Israeli 05... numbers normalize to 972...
# so 0500000001, +972500000001, 972500000001, and 972500000001@s.whatsapp.net
# all match. If a group stores a sender as a LID, add that LID too
# (bare digits or 12345678901234@lid).
WHATSAPP_RELAY_ALLOWED_SENDERS=0500000001,972500000002

# Short-term context attached to each webhook POST.
# 0 disables recent_messages (the field is sent as []).
WHATSAPP_RELAY_CONTEXT_MESSAGES=10
# auto (default): ALWAYS_JIDS get the last N group messages; name-triggered
# chats get bot-only history. bot_only forces bot-only everywhere.
# all includes the last N group messages even in name-triggered chats.
WHATSAPP_RELAY_CONTEXT_MODE=auto

GROK_WEBHOOK_URL=https://example.invalid/hooks/grok
GROK_WEBHOOK_SECRET=replace-with-a-long-random-secret

# Local reply server. Keep the bind on localhost; put HTTPS in front.
WHATSAPP_BRIDGE_REPLY_HOST=127.0.0.1
WHATSAPP_BRIDGE_REPLY_PORT=8787
WHATSAPP_BRIDGE_REPLY_TOKEN=replace-with-a-different-long-random-token

# Public HTTPS URL Grok Bot should call for replies (the tunnel or reverse proxy).
WHATSAPP_BRIDGE_REPLY_URL=https://example.invalid/reply

WHATSAPP_BRIDGE_URL=http://127.0.0.1:8080/api
WHATSAPP_MESSAGES_DB=/opt/whatsapp-mcp/whatsapp-bridge/store/messages.db
```

Optional:

- `WHATSAPP_RELAY_POLL_INTERVAL_SEC` — poll period (default `2`). Falls back to `WHATSAPP_POLL_INTERVAL_SEC` if set.
- `WHATSAPP_RELAY_LOOKBACK_HOURS` — on first start, how far back to read (default `0`, meaning "from now").
- `WHATSAPP_SENDER_NAMES` — `phone=Name,phone=Name` so the webhook `sender` field can be a display name.

`WHATSAPP_GROUPS` is not required in relay mode. Routing uses the relay allowlist only.

## Always-forward groups vs name-triggered groups

Both modes run together.

| Chat | Config | What gets forwarded |
|---|---|---|
| Dedicated assistant group | JID in `ALLOWED_JIDS` **and** `ALWAYS_JIDS` | Every inbound text message, plus voice notes |
| Shared group / DM | JID in `ALLOWED_JIDS` only | Only messages that invoke a `WHATSAPP_RELAY_TRIGGER_NAMES` name. Voice notes are never forwarded |
| Any other chat | not in `ALLOWED_JIDS` | Nothing |

If `WHATSAPP_RELAY_ALLOWED_SENDERS` is set, the rows above still apply, and a message is forwarded only when its sender matches that list. Other people in the same allowlisted group are ignored. Leave the variable unset or empty to allow every sender in those chats.

Name matching is case-insensitive and works in Hebrew and English. Examples that match trigger `Grok` / `גרוק`:

- `Grok what's the weather`
- `grok, remind me`
- `@Grok ping`
- `hey גרוק מה השעה?`

A longer word that merely contains the name (`Grokbot`) does not match.

The relay never forwards its own outbound replies, including messages sent through `/reply`. Messages you type on the same WhatsApp account are still eligible, because the bridge marks those `is_from_me=1` as well.

## Voice notes

Voice notes are forwarded only in `WHATSAPP_RELAY_ALWAYS_JIDS` chats. They still have to pass `WHATSAPP_RELAY_ALLOWED_JIDS` and, when set, `WHATSAPP_RELAY_ALLOWED_SENDERS`. Name-triggered shared groups never get voice-note webhooks, even if the caption contains a trigger name.

The `whatsapp-mcp` bridge stores both ordinary audio and WhatsApp PTT voice notes as `media_type=audio` (some rows may say `ptt`). Uncaptioned notes have empty `content`. The relay asks the local bridge `POST /download` with `{message_id, chat_jid}`, copies the decrypted file into a bounded in-memory registry (last 200 items or 1 hour, max 10 MB), and POSTs a webhook with:

```json
{
  "chat_jid": "120000000000000001@g.us",
  "sender": "Alex",
  "text": "",
  "timestamp": "2026-12-24 10:00:00+00:00",
  "message_id": "ABCD1234",
  "is_group": true,
  "recent_messages": [],
  "media_type": "audio",
  "media_url": "https://relay.example.invalid/media/opaqueMediaId",
  "media_mime": "audio/ogg"
}
```

`media_url` is derived from `WHATSAPP_BRIDGE_REPLY_URL` by replacing a trailing `/reply` with `/media/<media_id>`. If that env var is unset, the relay falls back to `http://<WHATSAPP_BRIDGE_REPLY_HOST>:<WHATSAPP_BRIDGE_REPLY_PORT>/media/<media_id>`.

Grok Bot downloads the audio with:

```http
GET /media/<media_id>
Authorization: Bearer <WHATSAPP_BRIDGE_REPLY_TOKEN>
```

The same reverse proxy or tunnel that forwards `/reply` to `127.0.0.1:8787` also exposes `/media/...`. Do not publish port 8787 itself.

## Sender allowlist

`WHATSAPP_RELAY_ALLOWED_SENDERS` is a comma-separated list of phone numbers, JIDs, or WhatsApp LIDs. Placeholders only:

```bash
WHATSAPP_RELAY_ALLOWED_SENDERS=0500000001,972500000002,+972-50-000-0003,972500000004@s.whatsapp.net,12345678901234@lid
```

Normalization:

- Whitespace is trimmed. A JID domain is lowercased.
- Phone / `@s.whatsapp.net` values drop `+`, spaces, dashes, parentheses, the domain, and a `:device` suffix (`972500000001:12@s.whatsapp.net` matches `972500000001`).
- A 10-digit Israeli mobile starting with `05` becomes `972` plus the rest without the leading `0`. So `0500000001`, `+972500000001`, `972500000001`, and `972500000001@s.whatsapp.net` are the same sender.
- An `@lid` entry matches that LID exactly after stripping a `:device` suffix. The live `whatsapp-mcp` bridge often stores `messages.sender` as the JID user part only (`972500000001` or the bare LID digits, no domain). A configured `12345678901234@lid` therefore also matches a row whose `sender` is `12345678901234`. History-sync rows may store the full `...@lid` or `...@s.whatsapp.net` value, including a device suffix; those match too.

Caveats from how the bridge stores `sender` and `is_from_me`:

- Live inbound rows use `msg.Info.Sender.User`, so the domain is usually missing. History sync can store a full participant JID (`...@s.whatsapp.net` or `...@lid`).
- Messages you type on the linked WhatsApp account are `is_from_me=1`. The relay still treats those as eligible (same as before); the loop guard, not `is_from_me`, blocks the bot's own `/reply` echoes. When the sender allowlist is set, those owner-typed rows pass only if the stored `sender` matches. Live rows usually store the linked account's number; history rows for `is_from_me` store that account's user part. Put your own number in `WHATSAPP_RELAY_ALLOWED_SENDERS` if you want messages typed on that phone to be forwarded.
- If `sender` is empty, a non-empty allowlist drops the row. The relay does not treat `is_from_me=1` as a bypass.
- When the allowlist is set, `recent_messages` also omits other people's texts so blocked senders are not forwarded as context.

Dropped rows are logged at info with `message_id` and `chat_jid` only.

## Webhook payload

Each forwarded message is a JSON POST to `GROK_WEBHOOK_URL`:

```http
Authorization: Bearer <GROK_WEBHOOK_SECRET>
Content-Type: application/json
```

```json
{
  "chat_jid": "120000000000000002@g.us",
  "sender": "Alex",
  "text": "Grok what's the weather",
  "timestamp": "2026-12-24 10:00:00+00:00",
  "message_id": "ABCD1234",
  "is_group": true,
  "recent_messages": [
    {
      "sender": "Alex",
      "text": "Grok what time is it",
      "timestamp": "2026-12-24 09:58:00+00:00",
      "is_bot": false
    },
    {
      "sender": "bot",
      "text": "It is 18 degrees.",
      "timestamp": "2026-12-24 09:58:04+00:00",
      "is_bot": true
    }
  ]
}
```

`recent_messages` is chronological (oldest to newest) and does **not** include the current message. `WHATSAPP_RELAY_CONTEXT_MESSAGES` caps the list (default `10`; `0` sends `[]`).

| Chat | Default context (`WHATSAPP_RELAY_CONTEXT_MODE=auto`) |
|---|---|
| JID in `ALWAYS_JIDS` | Last N messages in that chat, including user text and `/reply` bot replies |
| Name-triggered chat | Bot-only: last N previously forwarded/triggered messages and `/reply` bot replies. Unrelated group chatter is not sent |

Set `WHATSAPP_RELAY_CONTEXT_MODE=all` to include the last N group messages even in name-triggered chats. Set `bot_only` to use bot-only history in every chat.

`/reply` texts are stored per `chat_jid` so they show up later with `"is_bot": true`. They are still not relayed as new inbound events.

The process never logs `GROK_WEBHOOK_SECRET`.

## Reply endpoint

The relay listens on `WHATSAPP_BRIDGE_REPLY_HOST`:`WHATSAPP_BRIDGE_REPLY_PORT` (default `127.0.0.1:8787`).

- `GET /health` — `{"ok": true, "mode": "relay"}`. No auth, no secrets.
- `POST /reply` — send a WhatsApp message.
- `GET /media/<media_id>` — download a previously forwarded always-group voice note.

`POST /reply` requires:

```http
Authorization: Bearer <WHATSAPP_BRIDGE_REPLY_TOKEN>
Content-Type: application/json
```

```json
{"chat_jid": "120000000000000002@g.us", "text": "It is 18 degrees."}
```

`jid` and `message` are accepted as aliases. Documented primary fields are `chat_jid` and `text`.

| Status | Meaning |
|---|---|
| 200 | Sent through the local bridge |
| 400 | Invalid JSON or missing `chat_jid` / `text` |
| 401 | Missing/wrong Bearer token, or `WHATSAPP_BRIDGE_REPLY_TOKEN` unset |
| 403 | `chat_jid` is not in `WHATSAPP_RELAY_ALLOWED_JIDS` |

If the reply token is missing or empty, `/reply` fails closed (401). Auth uses a constant-time comparison.

`GET /media/<media_id>` uses the same Bearer token and constant-time check. Missing, wrong, or unset tokens return 401. Unknown, expired, unregistered, or oversized ids return 404. The handler never accepts a filesystem path and never looks up an arbitrary `messages.db` row from the URL.

| Status | Meaning |
|---|---|
| 200 | Audio bytes with `Content-Type` such as `audio/ogg` |
| 401 | Missing/wrong Bearer token, or `WHATSAPP_BRIDGE_REPLY_TOKEN` unset |
| 404 | Unknown, expired, or disallowed `media_id` |

## HTTPS in front of localhost

The reply server binds to localhost on purpose. Grok Bot needs a public HTTPS URL (`WHATSAPP_BRIDGE_REPLY_URL`). Terminate TLS with a reverse proxy or a tunnel. Do not publish port 8787 on the firewall. The proxy forwards the whole localhost server, so `/media/...` is available on the same public hostname as `/reply`.

### Caddy

```caddy
relay.example.invalid {
    reverse_proxy 127.0.0.1:8787
}
```

Then set `WHATSAPP_BRIDGE_REPLY_URL=https://relay.example.invalid/reply`.

### Cloudflare Tunnel

```bash
cloudflared tunnel --url http://127.0.0.1:8787
```

Use the HTTPS hostname Cloudflare prints, with `/reply` appended, as `WHATSAPP_BRIDGE_REPLY_URL`. Prefer a named tunnel for a stable hostname.

Grok Bot should send the same `Authorization: Bearer <WHATSAPP_BRIDGE_REPLY_TOKEN>` header on every `/reply` call and every `GET /media/<media_id>` download.

## Start, test, restart

```bash
sudo systemctl restart assistant
sudo systemctl status assistant --no-pager
journalctl -u assistant -n 50 --no-pager
```

Health check on the VM:

```bash
curl -sS http://127.0.0.1:8787/health
```

Authenticated reply (replace placeholders; run on the VM):

```bash
curl -sS -X POST http://127.0.0.1:8787/reply \
  -H "Authorization: Bearer ${WHATSAPP_BRIDGE_REPLY_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"chat_jid":"120000000000000001@g.us","text":"relay test"}'
```

Then send a WhatsApp message in an always-forward group, and a name-triggered message in a shared group. Confirm the webhook received JSON and that the bot's own `/reply` text did not bounce back as a new webhook event.

After any env change: `sudo systemctl restart assistant`.
