# Grok Bot WhatsApp relay ($0 AI cost)

This mode turns the assistant process into a WhatsApp pipe. It does not call Gemini, Claude, or Cursor. Matching messages are POSTed to your Grok Bot webhook. Grok Bot answers by calling a local authenticated `/reply` endpoint, which sends through the existing WhatsApp bridge.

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
| Dedicated assistant group | JID in `ALLOWED_JIDS` **and** `ALWAYS_JIDS` | Every inbound text message |
| Shared group / DM | JID in `ALLOWED_JIDS` only | Only messages that invoke a `WHATSAPP_RELAY_TRIGGER_NAMES` name |
| Any other chat | not in `ALLOWED_JIDS` | Nothing |

Name matching is case-insensitive and works in Hebrew and English. Examples that match trigger `Grok` / `גרוק`:

- `Grok what's the weather`
- `grok, remind me`
- `@Grok ping`
- `hey גרוק מה השעה?`

A longer word that merely contains the name (`Grokbot`) does not match.

The relay never forwards its own outbound replies, including messages sent through `/reply`. Messages you type on the same WhatsApp account are still eligible, because the bridge marks those `is_from_me=1` as well.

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
  "is_group": true
}
```

The process never logs `GROK_WEBHOOK_SECRET`.

## Reply endpoint

The relay listens on `WHATSAPP_BRIDGE_REPLY_HOST`:`WHATSAPP_BRIDGE_REPLY_PORT` (default `127.0.0.1:8787`).

- `GET /health` — `{"ok": true, "mode": "relay"}`. No auth, no secrets.
- `POST /reply` — send a WhatsApp message.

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

## HTTPS in front of localhost

The reply server binds to localhost on purpose. Grok Bot needs a public HTTPS URL (`WHATSAPP_BRIDGE_REPLY_URL`). Terminate TLS with a reverse proxy or a tunnel. Do not publish port 8787 on the firewall.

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

Grok Bot should send the same `Authorization: Bearer <WHATSAPP_BRIDGE_REPLY_TOKEN>` header on every `/reply` call.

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
