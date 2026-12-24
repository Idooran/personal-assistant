"""Zero-AI WhatsApp relay to an external webhook (Grok Bot).

When ``BOT_AGENT_CLI=relay``, the WhatsApp-only process polls the local
whatsapp-mcp bridge SQLite store and POSTs matching messages to
``GROK_WEBHOOK_URL``. No LLM, Gemini, or MCP calls are made.

Inbound routing (both modes together):
  - ``WHATSAPP_RELAY_ALLOWED_JIDS`` — hard allowlist. Other chats are ignored.
  - ``WHATSAPP_RELAY_ALWAYS_JIDS`` — subset of the allowlist; every message
    is forwarded (no trigger).
  - ``WHATSAPP_RELAY_TRIGGER_NAMES`` — for allowlisted chats *not* in the
    always-forward set, only messages that invoke one of these names are
    forwarded. If this list is empty, every allowlisted message is forwarded.

Outbound: a localhost HTTP server accepts authenticated ``POST /reply`` and
sends through the same bridge ``/send`` API the rest of the bot uses.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import httpx
from aiohttp import web

from bot.config import Config

log = logging.getLogger("bot.whatsapp_relay")

# Visual tag the AI listener prefixes on its own replies. Relay replies are
# sent untagged, but an inbound row that still carries this tag is treated as
# a bot echo so a mixed deployment cannot loop.
BOT_REPLY_TAG = "עוזר אישי:"

DEFAULT_REPLY_HOST = "127.0.0.1"
DEFAULT_REPLY_PORT = 8787
DEFAULT_POLL_INTERVAL_SEC = 2.0
WEBHOOK_TIMEOUT_SEC = 10.0
LOOP_GUARD_TTL_SEC = 180.0
PROCESSED_ID_CAP = 4000

# Hebrew block + Unicode word chars. Used so a trigger name is a whole token,
# not a substring of a longer word ("Grok" must not match "Grokbot").
_TOKEN_CHAR = r"0-9A-Za-z_\u0590-\u05FF"


def _csv_set(raw: str) -> frozenset[str]:
    return frozenset(
        part.strip()
        for part in (raw or "").replace("\n", ",").split(",")
        if part.strip()
    )


def _csv_tuple(raw: str) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for part in (raw or "").replace("\n", ",").split(","):
        item = part.strip()
        if not item:
            continue
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return tuple(out)


def _now_bridge_ts() -> str:
    """ISO-like timestamp matching the bridge's messages.db format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")


def tokens_equal(provided: str, expected: str) -> bool:
    """Constant-time equality that does not leak length via compare_digest."""
    if not expected:
        return False
    left = hashlib.sha256((provided or "").encode("utf-8")).digest()
    right = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(left, right)


def extract_bearer(header_value: str | None) -> str:
    raw = (header_value or "").strip()
    if not raw:
        return ""
    scheme, _, rest = raw.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return rest.strip()


def jid_allowed(chat_jid: str, allowed: Iterable[str]) -> bool:
    jid = (chat_jid or "").strip()
    return bool(jid) and jid in set(allowed)


def is_group_jid(chat_jid: str) -> bool:
    return (chat_jid or "").endswith("@g.us")


def _compile_trigger(name: str) -> re.Pattern[str] | None:
    token = (name or "").strip()
    if not token:
        return None
    escaped = re.escape(token)
    # Leading name/prefix, @mention, or the name as a whole word anywhere.
    return re.compile(
        rf"(?i)(?:^\s*@?{escaped}(?=$|[^\w\u0590-\u05FF])"
        rf"|(?:^|[^{_TOKEN_CHAR}])@{escaped}(?=$|[^{_TOKEN_CHAR}])"
        rf"|(?:^|[^{_TOKEN_CHAR}]){escaped}(?=$|[^{_TOKEN_CHAR}]))"
    )


def message_matches_trigger(text: str, trigger_names: Iterable[str]) -> bool:
    """True when `text` invokes one of `trigger_names` (Hebrew/English, any case).

    An empty trigger list means "no name filter" — the caller decides whether
    that should forward everything.
    """
    names = [n for n in trigger_names if (n or "").strip()]
    if not names:
        return True
    body = text or ""
    if not body.strip():
        return False
    for name in names:
        pattern = _compile_trigger(name)
        if pattern is not None and pattern.search(body):
            return True
    return False


def should_forward_message(
    *,
    chat_jid: str,
    text: str,
    allowed_jids: Iterable[str],
    always_jids: Iterable[str],
    trigger_names: Iterable[str],
) -> bool:
    """Allowlist + always-forward vs name-trigger routing."""
    if not jid_allowed(chat_jid, allowed_jids):
        return False
    if chat_jid.strip() in set(always_jids):
        return True
    names = tuple(n for n in trigger_names if (n or "").strip())
    if not names:
        return True
    return message_matches_trigger(text, names)


@dataclass
class RelayConfig:
    allowed_jids: frozenset[str]
    always_jids: frozenset[str]
    trigger_names: tuple[str, ...]
    webhook_url: str
    webhook_secret: str
    reply_token: str
    reply_host: str = DEFAULT_REPLY_HOST
    reply_port: int = DEFAULT_REPLY_PORT
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC
    messages_db: Path = Path("messages.db")
    bridge_url: str = "http://127.0.0.1:8080/api"
    sender_names: dict[str, str] = field(default_factory=dict)
    data_dir: Path = Path("bot/data")
    first_run_lookback_hours: float = 0.0

    @property
    def state_path(self) -> Path:
        return self.data_dir / "relay_state.json"


def load_relay_config(cfg: Config | None = None) -> RelayConfig:
    """Read relay env vars. Does not log secret values."""
    allowed = _csv_set(os.environ.get("WHATSAPP_RELAY_ALLOWED_JIDS", ""))
    always_raw = _csv_set(os.environ.get("WHATSAPP_RELAY_ALWAYS_JIDS", ""))
    always = frozenset(j for j in always_raw if j in allowed)
    ignored_always = always_raw - always
    if ignored_always:
        log.warning(
            "WHATSAPP_RELAY_ALWAYS_JIDS has %d JID(s) not in the allowlist; ignoring them",
            len(ignored_always),
        )

    poll_raw = (
        os.environ.get("WHATSAPP_RELAY_POLL_INTERVAL_SEC", "").strip()
        or os.environ.get("WHATSAPP_POLL_INTERVAL_SEC", "").strip()
        or str(DEFAULT_POLL_INTERVAL_SEC)
    )
    try:
        poll = float(poll_raw)
    except ValueError:
        poll = DEFAULT_POLL_INTERVAL_SEC
    if poll <= 0:
        poll = DEFAULT_POLL_INTERVAL_SEC

    port_raw = os.environ.get("WHATSAPP_BRIDGE_REPLY_PORT", "").strip() or str(
        DEFAULT_REPLY_PORT
    )
    try:
        port = int(port_raw)
    except ValueError:
        port = DEFAULT_REPLY_PORT

    lookback = 0.0
    if cfg is not None:
        lookback = float(getattr(cfg, "whatsapp_first_run_lookback_hours", 0.0) or 0.0)
    lookback_env = os.environ.get("WHATSAPP_RELAY_LOOKBACK_HOURS", "").strip()
    if lookback_env:
        try:
            lookback = float(lookback_env)
        except ValueError:
            pass

    messages_db = (
        cfg.whatsapp_messages_db
        if cfg is not None
        else Path(
            os.environ.get(
                "WHATSAPP_MESSAGES_DB",
                str(Path.home() / "tools/whatsapp-mcp/whatsapp-bridge/store/messages.db"),
            )
        )
    )
    bridge_url = (
        cfg.whatsapp_bridge_url
        if cfg is not None
        else os.environ.get("WHATSAPP_BRIDGE_URL", "http://127.0.0.1:8080/api").rstrip("/")
    )
    sender_names = dict(cfg.whatsapp_sender_names) if cfg is not None else {}
    data_dir = cfg.data_dir if cfg is not None else Path(
        os.environ.get("BOT_DATA_DIR", "bot/data")
    )

    return RelayConfig(
        allowed_jids=allowed,
        always_jids=always,
        trigger_names=_csv_tuple(os.environ.get("WHATSAPP_RELAY_TRIGGER_NAMES", "")),
        webhook_url=os.environ.get("GROK_WEBHOOK_URL", "").strip(),
        webhook_secret=os.environ.get("GROK_WEBHOOK_SECRET", "").strip(),
        reply_token=os.environ.get("WHATSAPP_BRIDGE_REPLY_TOKEN", "").strip(),
        reply_host=os.environ.get("WHATSAPP_BRIDGE_REPLY_HOST", "").strip()
        or DEFAULT_REPLY_HOST,
        reply_port=port,
        poll_interval_sec=poll,
        messages_db=messages_db,
        bridge_url=bridge_url,
        sender_names=sender_names,
        data_dir=data_dir,
        first_run_lookback_hours=lookback,
    )


def validate_relay_config(rcfg: RelayConfig) -> list[str]:
    """Return human-readable startup errors. Never includes secret values."""
    errors: list[str] = []
    if not rcfg.allowed_jids:
        errors.append("WHATSAPP_RELAY_ALLOWED_JIDS is empty")
    if not rcfg.webhook_url:
        errors.append("GROK_WEBHOOK_URL is empty")
    else:
        parsed = urlparse(rcfg.webhook_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            errors.append("GROK_WEBHOOK_URL must be an http(s) URL")
    if not rcfg.webhook_secret:
        errors.append("GROK_WEBHOOK_SECRET is empty")
    if not rcfg.reply_token:
        errors.append("WHATSAPP_BRIDGE_REPLY_TOKEN is empty")
    return errors


class LoopGuard:
    """Remembers replies sent through /reply so they are not relayed inbound."""

    def __init__(self, ttl_sec: float = LOOP_GUARD_TTL_SEC) -> None:
        self.ttl_sec = ttl_sec
        self._by_id: dict[str, float] = {}
        self._by_text: dict[tuple[str, str], float] = {}

    def _purge(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        cutoff = now - self.ttl_sec
        self._by_id = {k: ts for k, ts in self._by_id.items() if ts >= cutoff}
        self._by_text = {k: ts for k, ts in self._by_text.items() if ts >= cutoff}

    def register(self, chat_jid: str, text: str, message_id: str | None = None) -> None:
        now = time.monotonic()
        self._purge(now)
        body = (text or "").strip()
        jid = (chat_jid or "").strip()
        if jid and body:
            self._by_text[(jid, body)] = now
        mid = (message_id or "").strip()
        if mid and mid != "ok":
            self._by_id[mid] = now

    def is_echo(
        self,
        *,
        chat_jid: str,
        text: str,
        message_id: str = "",
        is_from_me: bool = False,
    ) -> bool:
        """True when this inbound row is one of our own outbound replies.

        Owner messages typed on the phone are also ``is_from_me=1`` on this
        bridge, so ``is_from_me`` alone is not a discriminator. Echo detection
        uses the outbound message id, the exact reply text we just sent, and
        the AI listener's reply tag.
        """
        self._purge()
        mid = (message_id or "").strip()
        if mid and mid in self._by_id:
            return True
        body = (text or "").strip()
        if body.startswith(BOT_REPLY_TAG):
            return True
        jid = (chat_jid or "").strip()
        if jid and body and (jid, body) in self._by_text:
            return True
        # Bridge may persist /send with the tag even when we posted plain text
        # in a mixed run; already handled above. is_from_me is accepted so
        # callers can pass the row through without a separate branch.
        _ = is_from_me
        return False


class RelayState:
    """Per-JID watermarks + processed message ids, persisted under data_dir."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.watermarks: dict[str, str] = {}
        self.processed: list[str] = []
        self._processed_set: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            log.warning("relay state unreadable (%s); starting fresh", e)
            return
        marks = raw.get("watermarks") or {}
        if isinstance(marks, dict):
            self.watermarks = {str(k): str(v) for k, v in marks.items() if k and v}
        ids = raw.get("processed") or []
        if isinstance(ids, list):
            for item in ids[-PROCESSED_ID_CAP:]:
                mid = str(item)
                if mid and mid not in self._processed_set:
                    self.processed.append(mid)
                    self._processed_set.add(mid)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "watermarks": self.watermarks,
            "processed": self.processed[-PROCESSED_ID_CAP:],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def is_processed(self, msg_id: str) -> bool:
        return msg_id in self._processed_set

    def mark_processed(self, msg_id: str) -> None:
        if not msg_id or msg_id in self._processed_set:
            return
        self.processed.append(msg_id)
        self._processed_set.add(msg_id)
        if len(self.processed) > PROCESSED_ID_CAP:
            drop = self.processed[:-PROCESSED_ID_CAP]
            self.processed = self.processed[-PROCESSED_ID_CAP:]
            self._processed_set.difference_update(drop)

    def watermark_for(self, chat_jid: str, lookback_hours: float) -> str:
        existing = self.watermarks.get(chat_jid)
        if existing:
            return existing
        if lookback_hours and lookback_hours > 0:
            from datetime import timedelta

            start = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
            stamp = start.strftime("%Y-%m-%d %H:%M:%S+00:00")
        else:
            stamp = _now_bridge_ts()
        self.watermarks[chat_jid] = stamp
        return stamp

    def bump(self, chat_jid: str, timestamp: str) -> None:
        if not timestamp:
            return
        current = self.watermarks.get(chat_jid, "")
        if timestamp > current:
            self.watermarks[chat_jid] = timestamp


def resolve_sender_label(
    sender: str,
    *,
    is_from_me: bool,
    sender_names: dict[str, str],
    chat_name: str | None = None,
) -> str:
    raw = (sender or "").strip()
    key = raw.split("@", 1)[0] if raw else ""
    mapped = sender_names.get(key) or sender_names.get(raw)
    if mapped:
        return mapped
    if chat_name:
        return chat_name
    if raw:
        return raw
    if is_from_me:
        return "me"
    return ""


def build_webhook_payload(
    *,
    chat_jid: str,
    sender: str,
    text: str,
    timestamp: str,
    message_id: str,
) -> dict[str, Any]:
    return {
        "chat_jid": chat_jid,
        "sender": sender,
        "text": text,
        "timestamp": timestamp,
        "message_id": message_id,
        "is_group": is_group_jid(chat_jid),
    }


def parse_reply_payload(data: Any) -> tuple[str, str] | None:
    """Return (chat_jid, text) from a /reply JSON body, or None if invalid."""
    if not isinstance(data, dict):
        return None
    chat_jid = data.get("chat_jid")
    if chat_jid is None:
        chat_jid = data.get("jid")
    text = data.get("text")
    if text is None:
        text = data.get("message")
    if not isinstance(chat_jid, str) or not isinstance(text, str):
        return None
    chat_jid = chat_jid.strip()
    if not chat_jid or not text.strip():
        return None
    return chat_jid, text


class WhatsAppRelay:
    def __init__(
        self,
        rcfg: RelayConfig,
        *,
        http: httpx.AsyncClient | None = None,
        loop_guard: LoopGuard | None = None,
        state: RelayState | None = None,
    ) -> None:
        self.rcfg = rcfg
        self.loop_guard = loop_guard or LoopGuard()
        self.state = state or RelayState(rcfg.state_path)
        self._http = http
        self._owns_http = http is None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=httpx.Timeout(WEBHOOK_TIMEOUT_SEC, connect=5.0))
        return self._http

    async def aclose(self) -> None:
        if self._site is not None:
            await self._site.stop()
            self._site = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    def _bridge_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            f"file:{self.rcfg.messages_db}?mode=ro",
            uri=True,
            timeout=5.0,
        )
        conn.row_factory = sqlite3.Row
        return conn

    def _chat_name(self, jid: str) -> str | None:
        if not jid or not self.rcfg.messages_db.exists():
            return None
        try:
            with self._bridge_conn() as conn:
                row = conn.execute(
                    "SELECT name FROM chats WHERE jid=? LIMIT 1", (jid,)
                ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        return (row["name"] or "").strip() or None

    def fetch_new_messages(self, chat_jid: str, after_ts: str) -> list[sqlite3.Row]:
        with self._bridge_conn() as conn:
            return list(
                conn.execute(
                    """SELECT id, chat_jid, sender, content, timestamp, is_from_me,
                              media_type
                       FROM messages
                       WHERE chat_jid = ?
                         AND timestamp > ?
                       ORDER BY timestamp ASC""",
                    (chat_jid, after_ts),
                ).fetchall()
            )

    def sender_for_row(self, row: sqlite3.Row) -> str:
        sender = (row["sender"] or "").strip()
        is_from_me = bool(row["is_from_me"])
        chat_name = None
        if sender:
            chat_name = self._chat_name(sender)
        return resolve_sender_label(
            sender,
            is_from_me=is_from_me,
            sender_names=self.rcfg.sender_names,
            chat_name=chat_name,
        )

    async def post_webhook(self, payload: dict[str, Any]) -> bool:
        """POST payload to GROK_WEBHOOK_URL. Never logs the webhook secret."""
        client = await self._client()
        headers = {
            "Authorization": f"Bearer {self.rcfg.webhook_secret}",
            "Content-Type": "application/json",
        }
        host = urlparse(self.rcfg.webhook_url).netloc or "webhook"
        try:
            resp = await client.post(
                self.rcfg.webhook_url,
                json=payload,
                headers=headers,
                timeout=WEBHOOK_TIMEOUT_SEC,
            )
        except httpx.TimeoutException:
            log.warning("relay webhook timeout host=%s message_id=%s", host, payload.get("message_id"))
            return False
        except httpx.HTTPError as e:
            log.warning(
                "relay webhook transport error host=%s message_id=%s err=%s",
                host, payload.get("message_id"), type(e).__name__,
            )
            return False
        if resp.status_code >= 400:
            log.warning(
                "relay webhook rejected host=%s status=%d message_id=%s",
                host, resp.status_code, payload.get("message_id"),
            )
            return False
        log.info(
            "relay forwarded chat=%s message_id=%s status=%d",
            payload.get("chat_jid"), payload.get("message_id"), resp.status_code,
        )
        return True

    async def send_whatsapp(self, chat_jid: str, text: str) -> str | None:
        """Send `text` through the local whatsapp-mcp bridge /send endpoint."""
        client = await self._client()
        url = self.rcfg.bridge_url.rstrip("/") + "/send"
        try:
            resp = await client.post(
                url,
                json={"recipient": chat_jid, "message": text},
                timeout=10.0,
            )
        except httpx.HTTPError as e:
            log.error("relay bridge /send transport error: %s", type(e).__name__)
            return None
        if resp.status_code >= 400:
            log.error("relay bridge /send rejected: status=%d", resp.status_code)
            return None
        try:
            data = resp.json()
        except Exception:
            data = {}
        if isinstance(data, dict) and data.get("success") is False:
            log.error("relay bridge /send returned failure")
            return None
        message_id = ""
        if isinstance(data, dict):
            message_id = str(data.get("message_id") or "")
        self.loop_guard.register(chat_jid, text, message_id or None)
        return message_id or "ok"

    def authorize_reply(self, authorization_header: str | None) -> bool:
        if not self.rcfg.reply_token:
            return False
        provided = extract_bearer(authorization_header)
        if not provided:
            return False
        return tokens_equal(provided, self.rcfg.reply_token)

    async def handle_reply(
        self,
        *,
        authorization_header: str | None,
        body: Any,
    ) -> tuple[int, dict[str, Any]]:
        if not self.authorize_reply(authorization_header):
            return 401, {"ok": False, "error": "unauthorized"}
        parsed = parse_reply_payload(body)
        if parsed is None:
            return 400, {"ok": False, "error": "invalid payload"}
        chat_jid, text = parsed
        if not jid_allowed(chat_jid, self.rcfg.allowed_jids):
            return 403, {"ok": False, "error": "chat_jid not allowed"}
        message_id = await self.send_whatsapp(chat_jid, text)
        if not message_id:
            return 502, {"ok": False, "error": "whatsapp send failed"}
        return 200, {"ok": True, "chat_jid": chat_jid, "message_id": message_id}

    def should_relay_row(self, row: sqlite3.Row) -> bool:
        chat_jid = (row["chat_jid"] or "").strip()
        text = (row["content"] or "").strip()
        msg_id = str(row["id"] or "")
        is_from_me = bool(row["is_from_me"])
        if not text:
            return False
        if self.loop_guard.is_echo(
            chat_jid=chat_jid, text=text, message_id=msg_id, is_from_me=is_from_me
        ):
            return False
        return should_forward_message(
            chat_jid=chat_jid,
            text=text,
            allowed_jids=self.rcfg.allowed_jids,
            always_jids=self.rcfg.always_jids,
            trigger_names=self.rcfg.trigger_names,
        )

    async def poll_once(self) -> None:
        if not self.rcfg.messages_db.exists():
            return
        dirty = False
        for chat_jid in sorted(self.rcfg.allowed_jids):
            watermark = self.state.watermark_for(
                chat_jid, self.rcfg.first_run_lookback_hours
            )
            try:
                rows = self.fetch_new_messages(chat_jid, watermark)
            except sqlite3.Error as e:
                log.warning("relay messages.db read failed: %s", e)
                continue
            for row in rows:
                msg_id = str(row["id"] or "")
                ts = str(row["timestamp"] or "")
                if self.state.is_processed(msg_id):
                    self.state.bump(chat_jid, ts)
                    dirty = True
                    continue
                if not self.should_relay_row(row):
                    self.state.mark_processed(msg_id)
                    self.state.bump(chat_jid, ts)
                    dirty = True
                    continue
                payload = build_webhook_payload(
                    chat_jid=chat_jid,
                    sender=self.sender_for_row(row),
                    text=(row["content"] or "").strip(),
                    timestamp=ts,
                    message_id=msg_id,
                )
                ok = await self.post_webhook(payload)
                if not ok:
                    # Leave watermark behind this row so the next poll retries.
                    break
                self.state.mark_processed(msg_id)
                self.state.bump(chat_jid, ts)
                dirty = True
        if dirty:
            try:
                self.state.save()
            except OSError as e:
                log.warning("relay state save failed: %s", e)

    def build_app(self) -> web.Application:
        app = web.Application()

        async def health(_request: web.Request) -> web.Response:
            return web.json_response({"ok": True, "mode": "relay"})

        async def reply(request: web.Request) -> web.Response:
            try:
                body = await request.json()
            except Exception:
                if not self.authorize_reply(request.headers.get("Authorization")):
                    return web.json_response(
                        {"ok": False, "error": "unauthorized"}, status=401
                    )
                return web.json_response(
                    {"ok": False, "error": "invalid payload"}, status=400
                )
            status, payload = await self.handle_reply(
                authorization_header=request.headers.get("Authorization"),
                body=body,
            )
            return web.json_response(payload, status=status)

        app.router.add_get("/health", health)
        app.router.add_post("/reply", reply)
        return app

    async def start_http(self) -> None:
        app = self.build_app()
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(
            self._runner, self.rcfg.reply_host, self.rcfg.reply_port
        )
        await self._site.start()
        log.info(
            "relay reply server listening on %s:%d",
            self.rcfg.reply_host, self.rcfg.reply_port,
        )

    async def run(self, stop: asyncio.Event) -> None:
        errors = validate_relay_config(self.rcfg)
        if errors:
            for err in errors:
                log.error("relay config: %s", err)
            raise RuntimeError("relay configuration is incomplete")

        log.info(
            "whatsapp relay starting (allowlist=%d always=%d triggers=%d poll=%.1fs, $0 AI)",
            len(self.rcfg.allowed_jids),
            len(self.rcfg.always_jids),
            len(self.rcfg.trigger_names),
            self.rcfg.poll_interval_sec,
        )
        if not self.rcfg.messages_db.exists():
            log.warning(
                "whatsapp messages.db not found at %s — relay idle until it appears",
                self.rcfg.messages_db,
            )
        await self.start_http()
        for chat_jid in self.rcfg.allowed_jids:
            self.state.watermark_for(chat_jid, self.rcfg.first_run_lookback_hours)
        try:
            self.state.save()
        except OSError as e:
            log.warning("relay state save failed: %s", e)
        try:
            while not stop.is_set():
                try:
                    await self.poll_once()
                except Exception:  # noqa: BLE001 — never let one bad poll kill the loop
                    log.exception("relay poll raised; continuing")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.rcfg.poll_interval_sec)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self.aclose()


async def run_relay(cfg: Config, stop: asyncio.Event) -> None:
    rcfg = load_relay_config(cfg)
    relay = WhatsAppRelay(rcfg)
    await relay.run(stop)
