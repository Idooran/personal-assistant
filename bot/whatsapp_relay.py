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
  - ``WHATSAPP_RELAY_ALLOWED_SENDERS`` — optional sender allowlist. When unset
    or empty, every sender in an allowlisted chat is eligible. When set, only
    matching phones / JIDs / LIDs are forwarded.

Voice notes (``media_type`` ``audio`` or ``ptt``) are forwarded only from
``WHATSAPP_RELAY_ALWAYS_JIDS`` chats. The VM does not transcribe them. The
relay downloads the file through the bridge ``/download`` API and exposes it
at authenticated ``GET /media/<media_id>`` so Grok Bot can fetch and
transcribe on its side.

Outbound: a localhost HTTP server accepts authenticated ``POST /reply`` and
``GET /media/<media_id>``, and sends through the same bridge ``/send`` API
the rest of the bot uses.

Each webhook payload includes ``recent_messages``: the last N prior messages
for that chat. Always-forward groups get full group context; name-triggered
groups default to bot-only history so unrelated chatter is not sent.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse, urlunparse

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
DEFAULT_CONTEXT_MESSAGES = 10
DEFAULT_CONTEXT_MODE = "auto"
WEBHOOK_TIMEOUT_SEC = 10.0
DOWNLOAD_TIMEOUT_SEC = 60.0
LOOP_GUARD_TTL_SEC = 180.0
PROCESSED_ID_CAP = 4000
HISTORY_CAP_PER_CHAT = 200
CONTEXT_MODES = frozenset({"auto", "bot_only", "all"})
VOICE_MEDIA_TYPES = frozenset({"audio", "ptt"})
MEDIA_REGISTRY_CAP = 200
MEDIA_REGISTRY_TTL_SEC = 3600.0
MEDIA_MAX_BYTES = 10 * 1024 * 1024
_MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_AUDIO_MIME_BY_SUFFIX = {
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".oga": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
}

# Hebrew block + Unicode word chars. Used so a trigger name is a whole token,
# not a substring of a longer word ("Grok" must not match "Grokbot").
_TOKEN_CHAR = r"0-9A-Za-z_\u0590-\u05FF"
_PHONE_PUNCT = re.compile(r"[\s+\-().]")
_DEVICE_SUFFIX = re.compile(r":\d+$")
_PHONE_DOMAINS = frozenset({"", "s.whatsapp.net", "c.us"})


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


def normalize_sender_identity(raw: str) -> tuple[str, str] | None:
    """Return ``("phone", digits)`` or ``("lid", lid_user)``, or None.

    Phone / ``@s.whatsapp.net`` values drop ``+``, spaces, dashes, parentheses,
    the ``@s.whatsapp.net`` domain, and a ``:device`` suffix. A 10-digit Israeli
    mobile starting with ``05`` becomes ``972`` plus the number without the
    leading ``0``, so ``0500000001`` and ``+972500000001`` match.

    ``@lid`` values keep the LID user part (device suffix stripped) and are
    matched exactly. Bare digits with no domain are treated as phones here;
    ``sender_is_allowed`` also compares those digits to configured LID users
    because the live whatsapp-mcp bridge stores ``Sender.User`` only.
    """
    text = (raw or "").strip()
    if not text:
        return None
    user, sep, domain = text.partition("@")
    user = _DEVICE_SUFFIX.sub("", user.strip())
    domain = domain.strip().lower() if sep else ""
    if not user:
        return None
    if domain == "lid":
        return ("lid", user)
    if domain not in _PHONE_DOMAINS:
        return None
    digits = _PHONE_PUNCT.sub("", user)
    if not digits.isdigit():
        return None
    if len(digits) == 10 and digits.startswith("05"):
        digits = "972" + digits[1:]
    return ("phone", digits)


def parse_allowed_senders(raw: str) -> frozenset[str]:
    """Parse ``WHATSAPP_RELAY_ALLOWED_SENDERS`` into canonical ``p:`` / ``l:`` keys."""
    out: set[str] = set()
    skipped = 0
    for part in (raw or "").replace("\n", ",").split(","):
        item = part.strip()
        if not item:
            continue
        ident = normalize_sender_identity(item)
        if ident is None:
            skipped += 1
            continue
        kind, value = ident
        out.add(("l:" if kind == "lid" else "p:") + value)
    if skipped:
        log.warning(
            "WHATSAPP_RELAY_ALLOWED_SENDERS skipped %d unreadable entr%s",
            skipped,
            "y" if skipped == 1 else "ies",
        )
    return frozenset(out)


def sender_is_allowed(sender: str, allowed_senders: Iterable[str]) -> bool:
    """True when the sender allowlist is empty or ``sender`` matches an entry.

    An empty ``sender`` never matches a non-empty allowlist. ``is_from_me=1``
    rows are not exempt: the bridge stores the linked account on those rows,
    so that number (or LID) must be listed if owner-typed messages should pass.
    """
    allowed = {item for item in allowed_senders if item}
    if not allowed:
        return True
    ident = normalize_sender_identity(sender)
    if ident is None:
        return False
    kind, value = ident
    if kind == "lid":
        return f"l:{value}" in allowed
    if f"p:{value}" in allowed:
        return True
    # Live bridge rows often persist a LID as bare digits with no @lid domain.
    return f"l:{value}" in allowed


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


def resolve_context_mode(
    chat_jid: str,
    *,
    always_jids: Iterable[str],
    context_mode: str,
) -> str:
    """Return ``all`` or ``bot_only`` for this chat.

    ``auto`` (default): always-forward groups get the last N group messages;
    name-triggered groups get bot-only history so unrelated chatter stays local.
    """
    mode = (context_mode or DEFAULT_CONTEXT_MODE).strip().lower()
    if mode == "all":
        return "all"
    if mode == "bot_only":
        return "bot_only"
    if (chat_jid or "").strip() in set(always_jids):
        return "all"
    return "bot_only"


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


def is_voice_media(media_type: str) -> bool:
    return (media_type or "").strip().lower() in VOICE_MEDIA_TYPES


def audio_mime_for_path(path: Path) -> str:
    return _AUDIO_MIME_BY_SUFFIX.get(path.suffix.lower(), "audio/ogg")


def media_public_url(
    media_id: str,
    *,
    reply_url: str,
    host: str,
    port: int,
) -> str:
    """Public URL Grok Bot should GET for a registered voice note."""
    mid = (media_id or "").strip()
    base = (reply_url or "").strip()
    if base:
        parsed = urlparse(base)
        path = parsed.path or ""
        trimmed = path.rstrip("/")
        if trimmed.endswith("/reply"):
            new_path = trimmed[: -len("/reply")] + f"/media/{mid}"
        else:
            new_path = f"{trimmed}/media/{mid}" if trimmed else f"/media/{mid}"
        return urlunparse(parsed._replace(path=new_path, params="", query="", fragment=""))
    bind_host = (host or DEFAULT_REPLY_HOST).strip() or DEFAULT_REPLY_HOST
    return f"http://{bind_host}:{int(port)}/media/{mid}"


def valid_media_id(media_id: str) -> bool:
    return bool(_MEDIA_ID_RE.fullmatch((media_id or "").strip()))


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
    context_messages: int = DEFAULT_CONTEXT_MESSAGES
    context_mode: str = DEFAULT_CONTEXT_MODE
    allowed_senders: frozenset[str] = field(default_factory=frozenset)
    reply_url: str = ""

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

    context_raw = os.environ.get("WHATSAPP_RELAY_CONTEXT_MESSAGES", "").strip()
    try:
        context_messages = (
            int(context_raw) if context_raw else DEFAULT_CONTEXT_MESSAGES
        )
    except ValueError:
        context_messages = DEFAULT_CONTEXT_MESSAGES
    if context_messages < 0:
        context_messages = 0

    context_mode = (
        os.environ.get("WHATSAPP_RELAY_CONTEXT_MODE", "").strip().lower()
        or DEFAULT_CONTEXT_MODE
    )
    if context_mode not in CONTEXT_MODES:
        log.warning(
            "WHATSAPP_RELAY_CONTEXT_MODE=%r is invalid; using %s",
            context_mode, DEFAULT_CONTEXT_MODE,
        )
        context_mode = DEFAULT_CONTEXT_MODE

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
        context_messages=context_messages,
        context_mode=context_mode,
        allowed_senders=parse_allowed_senders(
            os.environ.get("WHATSAPP_RELAY_ALLOWED_SENDERS", "")
        ),
        reply_url=os.environ.get("WHATSAPP_BRIDGE_REPLY_URL", "").strip(),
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


def _history_event(
    *,
    msg_id: str,
    sender: str,
    text: str,
    timestamp: str,
    is_bot: bool,
    forwarded: bool,
) -> dict[str, Any]:
    return {
        "id": msg_id,
        "sender": sender,
        "text": text,
        "timestamp": timestamp,
        "is_bot": bool(is_bot),
        "forwarded": bool(forwarded),
    }


class RelayState:
    """Per-JID watermarks, processed ids, and short conversation history."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.watermarks: dict[str, str] = {}
        self.processed: list[str] = []
        self._processed_set: set[str] = set()
        self.history: dict[str, list[dict[str, Any]]] = {}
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
        hist = raw.get("history") or {}
        if isinstance(hist, dict):
            for jid, events in hist.items():
                if not jid or not isinstance(events, list):
                    continue
                cleaned: list[dict[str, Any]] = []
                for ev in events[-HISTORY_CAP_PER_CHAT:]:
                    if not isinstance(ev, dict):
                        continue
                    text = str(ev.get("text") or "").strip()
                    if not text:
                        continue
                    cleaned.append(
                        _history_event(
                            msg_id=str(ev.get("id") or ""),
                            sender=str(ev.get("sender") or ""),
                            text=text,
                            timestamp=str(ev.get("timestamp") or ""),
                            is_bot=bool(ev.get("is_bot")),
                            forwarded=bool(ev.get("forwarded")),
                        )
                    )
                if cleaned:
                    self.history[str(jid)] = cleaned

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "watermarks": self.watermarks,
            "processed": self.processed[-PROCESSED_ID_CAP:],
            "history": {
                jid: events[-HISTORY_CAP_PER_CHAT:]
                for jid, events in self.history.items()
            },
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def chat_history(self, chat_jid: str) -> list[dict[str, Any]]:
        return list(self.history.get(chat_jid, []))

    def record_event(
        self,
        chat_jid: str,
        *,
        msg_id: str,
        sender: str,
        text: str,
        timestamp: str,
        is_bot: bool,
        forwarded: bool,
    ) -> None:
        jid = (chat_jid or "").strip()
        body = (text or "").strip()
        if not jid or not body:
            return
        events = self.history.setdefault(jid, [])
        mid = (msg_id or "").strip()
        if mid:
            for ev in events:
                if ev.get("id") == mid:
                    ev["sender"] = sender or ev.get("sender") or ""
                    ev["text"] = body
                    ev["timestamp"] = timestamp or ev.get("timestamp") or ""
                    ev["is_bot"] = bool(is_bot or ev.get("is_bot"))
                    ev["forwarded"] = bool(forwarded or ev.get("forwarded"))
                    return
        events.append(
            _history_event(
                msg_id=mid,
                sender=sender,
                text=body,
                timestamp=timestamp,
                is_bot=is_bot,
                forwarded=forwarded,
            )
        )
        if len(events) > HISTORY_CAP_PER_CHAT:
            self.history[jid] = events[-HISTORY_CAP_PER_CHAT:]

    def mark_forwarded(self, chat_jid: str, msg_id: str) -> None:
        mid = (msg_id or "").strip()
        if not mid:
            return
        for ev in self.history.get(chat_jid, []):
            if ev.get("id") == mid:
                ev["forwarded"] = True
                return

    def is_bot_message(self, chat_jid: str, msg_id: str, text: str) -> bool:
        mid = (msg_id or "").strip()
        body = (text or "").strip()
        for ev in self.history.get(chat_jid, []):
            if not ev.get("is_bot"):
                continue
            ev_id = str(ev.get("id") or "")
            if mid and ev_id and ev_id == mid:
                return True
            if body and ev.get("text") == body and (not mid or not ev_id):
                return True
        return False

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


def public_recent_message(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "sender": str(event.get("sender") or ""),
        "text": str(event.get("text") or ""),
        "timestamp": str(event.get("timestamp") or ""),
        "is_bot": bool(event.get("is_bot")),
    }


def cap_recent_messages(
    events: list[dict[str, Any]],
    *,
    limit: int,
    exclude_id: str = "",
) -> list[dict[str, Any]]:
    """Oldest-to-newest slice of at most `limit` events, excluding `exclude_id`."""
    if limit <= 0:
        return []
    skip = (exclude_id or "").strip()
    filtered = [
        public_recent_message(ev)
        for ev in events
        if (ev.get("text") or "").strip() and (not skip or str(ev.get("id") or "") != skip)
    ]
    return filtered[-limit:]


def build_webhook_payload(
    *,
    chat_jid: str,
    sender: str,
    text: str,
    timestamp: str,
    message_id: str,
    recent_messages: list[dict[str, Any]] | None = None,
    media_type: str = "",
    media_url: str = "",
    media_mime: str = "",
) -> dict[str, Any]:
    payload = {
        "chat_jid": chat_jid,
        "sender": sender,
        "text": text,
        "timestamp": timestamp,
        "message_id": message_id,
        "is_group": is_group_jid(chat_jid),
        "recent_messages": list(recent_messages or []),
    }
    if media_type:
        payload["media_type"] = media_type
        payload["media_url"] = media_url
        payload["media_mime"] = media_mime
    return payload


@dataclass
class RegisteredMedia:
    path: Path
    mime: str
    registered_at: float


class MediaRegistry:
    """In-memory map of opaque media ids to downloaded voice-note files."""

    def __init__(
        self,
        media_dir: Path,
        *,
        cap: int = MEDIA_REGISTRY_CAP,
        ttl_sec: float = MEDIA_REGISTRY_TTL_SEC,
        max_bytes: int = MEDIA_MAX_BYTES,
    ) -> None:
        self.media_dir = media_dir
        self.cap = cap
        self.ttl_sec = ttl_sec
        self.max_bytes = max_bytes
        self._items: OrderedDict[str, RegisteredMedia] = OrderedDict()

    def _purge(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        cutoff = now - self.ttl_sec
        expired = [mid for mid, item in self._items.items() if item.registered_at < cutoff]
        for mid in expired:
            self._drop(mid)
        while len(self._items) > self.cap:
            oldest = next(iter(self._items))
            self._drop(oldest)

    def _drop(self, media_id: str) -> None:
        item = self._items.pop(media_id, None)
        if item is None:
            return
        try:
            if item.path.is_file() and self._is_managed_path(item.path):
                item.path.unlink()
        except OSError:
            pass

    def _is_managed_path(self, path: Path) -> bool:
        try:
            resolved = path.resolve()
            root = self.media_dir.resolve()
            return resolved == root or root in resolved.parents
        except OSError:
            return False

    def register_file(self, source: Path, mime: str) -> str | None:
        """Copy `source` into the registry. Returns media_id, or None on failure."""
        self._purge()
        try:
            src = source.resolve()
        except OSError:
            return None
        if not src.is_file():
            return None
        try:
            size = src.stat().st_size
        except OSError:
            return None
        if size <= 0 or size > self.max_bytes:
            log.warning("relay media rejected size=%d max=%d", size, self.max_bytes)
            return None
        self.media_dir.mkdir(parents=True, exist_ok=True)
        media_id = secrets.token_urlsafe(18)
        suffix = src.suffix.lower() if src.suffix else ".ogg"
        if suffix not in _AUDIO_MIME_BY_SUFFIX:
            suffix = ".ogg"
        dest = self.media_dir / f"{media_id}{suffix}"
        try:
            shutil.copy2(src, dest)
        except OSError as e:
            log.warning("relay media copy failed: %s", type(e).__name__)
            return None
        self._items[media_id] = RegisteredMedia(
            path=dest,
            mime=mime or audio_mime_for_path(dest),
            registered_at=time.monotonic(),
        )
        self._purge()
        return media_id

    def get(self, media_id: str) -> RegisteredMedia | None:
        mid = (media_id or "").strip()
        if not valid_media_id(mid):
            return None
        self._purge()
        item = self._items.get(mid)
        if item is None:
            return None
        if not self._is_managed_path(item.path) or not item.path.is_file():
            self._drop(mid)
            return None
        try:
            size = item.path.stat().st_size
        except OSError:
            self._drop(mid)
            return None
        if size <= 0 or size > self.max_bytes:
            self._drop(mid)
            return None
        return item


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
        self.media = MediaRegistry(rcfg.data_dir / "relay_media")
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
                              media_type, filename
                       FROM messages
                       WHERE chat_jid = ?
                         AND timestamp > ?
                       ORDER BY timestamp ASC""",
                    (chat_jid, after_ts),
                ).fetchall()
            )

    def fetch_prior_bridge_messages(
        self, chat_jid: str, before_ts: str, exclude_id: str, limit: int
    ) -> list[sqlite3.Row]:
        """Last `limit` text rows in this chat strictly before the current message."""
        if limit <= 0 or not self.rcfg.messages_db.exists():
            return []
        fetch_n = max(limit * 3, limit)
        with self._bridge_conn() as conn:
            rows = list(
                conn.execute(
                    """SELECT id, chat_jid, sender, content, timestamp, is_from_me,
                              media_type
                       FROM messages
                       WHERE chat_jid = ?
                         AND content IS NOT NULL
                         AND content != ''
                         AND (
                           timestamp < ?
                           OR (timestamp = ? AND id != ?)
                         )
                       ORDER BY timestamp DESC, id DESC
                       LIMIT ?""",
                    (chat_jid, before_ts, before_ts, exclude_id, fetch_n),
                ).fetchall()
            )
        rows.reverse()
        return rows

    def _row_is_bot(self, row: sqlite3.Row) -> bool:
        chat_jid = (row["chat_jid"] or "").strip()
        text = (row["content"] or "").strip()
        msg_id = str(row["id"] or "")
        is_from_me = bool(row["is_from_me"])
        if text.startswith(BOT_REPLY_TAG):
            return True
        if self.state.is_bot_message(chat_jid, msg_id, text):
            return True
        return self.loop_guard.is_echo(
            chat_jid=chat_jid, text=text, message_id=msg_id, is_from_me=is_from_me
        )

    def recent_messages_for(
        self,
        *,
        chat_jid: str,
        current_id: str,
        current_ts: str,
    ) -> list[dict[str, Any]]:
        limit = int(self.rcfg.context_messages or 0)
        if limit <= 0:
            return []
        mode = resolve_context_mode(
            chat_jid,
            always_jids=self.rcfg.always_jids,
            context_mode=self.rcfg.context_mode,
        )
        if mode == "bot_only":
            events = [
                ev
                for ev in self.state.chat_history(chat_jid)
                if ev.get("forwarded") or ev.get("is_bot")
            ]
            return cap_recent_messages(events, limit=limit, exclude_id=current_id)

        merged: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_bot_texts: set[str] = set()
        try:
            rows = self.fetch_prior_bridge_messages(
                chat_jid, current_ts, current_id, limit
            )
        except sqlite3.Error as e:
            log.warning("relay context db read failed: %s", e)
            rows = []
        for row in rows:
            msg_id = str(row["id"] or "")
            text = (row["content"] or "").strip()
            if not text or msg_id == current_id:
                continue
            is_bot = self._row_is_bot(row)
            if not is_bot and not sender_is_allowed(
                str(row["sender"] or ""), self.rcfg.allowed_senders
            ):
                continue
            sender = "bot" if is_bot else self.sender_for_row(row)
            merged.append(
                _history_event(
                    msg_id=msg_id,
                    sender=sender,
                    text=text,
                    timestamp=str(row["timestamp"] or ""),
                    is_bot=is_bot,
                    forwarded=False,
                )
            )
            if msg_id:
                seen_ids.add(msg_id)
            if is_bot:
                seen_bot_texts.add(text)
        for ev in self.state.chat_history(chat_jid):
            if not ev.get("is_bot"):
                continue
            ev_id = str(ev.get("id") or "")
            if ev_id and ev_id == current_id:
                continue
            if ev_id and ev_id in seen_ids:
                continue
            if ev.get("text") in seen_bot_texts:
                continue
            merged.append(ev)
            if ev_id:
                seen_ids.add(ev_id)
            seen_bot_texts.add(str(ev.get("text") or ""))
        merged.sort(key=lambda ev: (str(ev.get("timestamp") or ""), str(ev.get("id") or "")))
        return cap_recent_messages(merged, limit=limit, exclude_id=current_id)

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
        self.state.record_event(
            chat_jid,
            msg_id=message_id if message_id and message_id != "ok" else "",
            sender="bot",
            text=text,
            timestamp=_now_bridge_ts(),
            is_bot=True,
            forwarded=False,
        )
        try:
            self.state.save()
        except OSError as e:
            log.warning("relay state save failed after /reply: %s", e)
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

    def _row_media_type(self, row: sqlite3.Row) -> str:
        try:
            return (row["media_type"] or "").strip().lower()
        except (KeyError, IndexError):
            return ""

    async def download_bridge_media(self, msg_id: str, chat_jid: str) -> Path | None:
        """Ask the local bridge to decrypt media for this message id."""
        client = await self._client()
        url = self.rcfg.bridge_url.rstrip("/") + "/download"
        try:
            resp = await client.post(
                url,
                json={"message_id": msg_id, "chat_jid": chat_jid},
                timeout=DOWNLOAD_TIMEOUT_SEC,
            )
        except httpx.HTTPError as e:
            log.warning(
                "relay bridge /download transport error message_id=%s err=%s",
                msg_id, type(e).__name__,
            )
            return None
        if resp.status_code >= 400:
            log.warning(
                "relay bridge /download rejected message_id=%s status=%d",
                msg_id, resp.status_code,
            )
            return None
        try:
            data = resp.json()
        except Exception:
            data = {}
        if not isinstance(data, dict) or not data.get("success"):
            log.warning("relay bridge /download failed message_id=%s", msg_id)
            return None
        path = data.get("path")
        if not path:
            log.warning("relay bridge /download missing path message_id=%s", msg_id)
            return None
        downloaded = Path(str(path))
        if not downloaded.is_file():
            log.warning("relay bridge /download file missing message_id=%s", msg_id)
            return None
        return downloaded

    def should_relay_row(self, row: sqlite3.Row) -> bool:
        chat_jid = (row["chat_jid"] or "").strip()
        text = (row["content"] or "").strip()
        msg_id = str(row["id"] or "")
        is_from_me = bool(row["is_from_me"])
        media_type = self._row_media_type(row)
        voice = is_voice_media(media_type)
        if not text and not voice:
            return False
        if self.state.is_bot_message(chat_jid, msg_id, ""):
            return False
        if text and self.loop_guard.is_echo(
            chat_jid=chat_jid, text=text, message_id=msg_id, is_from_me=is_from_me
        ):
            return False
        if not sender_is_allowed(str(row["sender"] or ""), self.rcfg.allowed_senders):
            log.info(
                "relay dropped message_id=%s chat=%s reason=sender_not_allowed",
                msg_id,
                chat_jid,
            )
            return False
        if voice:
            if not jid_allowed(chat_jid, self.rcfg.allowed_jids):
                return False
            if chat_jid not in self.rcfg.always_jids:
                log.info(
                    "relay dropped message_id=%s chat=%s reason=voice_not_always_chat",
                    msg_id,
                    chat_jid,
                )
                return False
            return True
        return should_forward_message(
            chat_jid=chat_jid,
            text=text,
            allowed_jids=self.rcfg.allowed_jids,
            always_jids=self.rcfg.always_jids,
            trigger_names=self.rcfg.trigger_names,
        )

    async def handle_media(
        self,
        *,
        authorization_header: str | None,
        media_id: str,
    ) -> tuple[int, dict[str, Any] | None, RegisteredMedia | None]:
        if not self.authorize_reply(authorization_header):
            return 401, {"ok": False, "error": "unauthorized"}, None
        item = self.media.get(media_id)
        if item is None:
            return 404, {"ok": False, "error": "not found"}, None
        return 200, None, item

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
                text = (row["content"] or "").strip()
                media_type = self._row_media_type(row)
                voice = is_voice_media(media_type)
                is_bot = bool(text) and self._row_is_bot(row)
                sender = "bot" if is_bot else self.sender_for_row(row)
                history_text = text or ("[voice]" if voice else "")
                if history_text:
                    self.state.record_event(
                        chat_jid,
                        msg_id=msg_id,
                        sender=sender,
                        text=history_text,
                        timestamp=ts,
                        is_bot=is_bot,
                        forwarded=False,
                    )
                    dirty = True
                if self.state.is_processed(msg_id):
                    self.state.bump(chat_jid, ts)
                    dirty = True
                    continue
                if not self.should_relay_row(row):
                    self.state.mark_processed(msg_id)
                    self.state.bump(chat_jid, ts)
                    dirty = True
                    continue
                media_url = ""
                media_mime = ""
                payload_media_type = ""
                if voice:
                    downloaded = await self.download_bridge_media(msg_id, chat_jid)
                    if downloaded is None:
                        # Retry on the next poll; do not skip later rows.
                        break
                    media_mime = audio_mime_for_path(downloaded)
                    media_id = self.media.register_file(downloaded, media_mime)
                    if not media_id:
                        self.state.mark_processed(msg_id)
                        self.state.bump(chat_jid, ts)
                        dirty = True
                        continue
                    payload_media_type = "audio"
                    media_url = media_public_url(
                        media_id,
                        reply_url=self.rcfg.reply_url,
                        host=self.rcfg.reply_host,
                        port=self.rcfg.reply_port,
                    )
                payload = build_webhook_payload(
                    chat_jid=chat_jid,
                    sender=self.sender_for_row(row),
                    text=text,
                    timestamp=ts,
                    message_id=msg_id,
                    recent_messages=self.recent_messages_for(
                        chat_jid=chat_jid,
                        current_id=msg_id,
                        current_ts=ts,
                    ),
                    media_type=payload_media_type,
                    media_url=media_url,
                    media_mime=media_mime,
                )
                ok = await self.post_webhook(payload)
                if not ok:
                    # Leave watermark behind this row so the next poll retries.
                    break
                self.state.mark_processed(msg_id)
                self.state.mark_forwarded(chat_jid, msg_id)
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

        async def media(request: web.Request) -> web.Response:
            status, payload, item = await self.handle_media(
                authorization_header=request.headers.get("Authorization"),
                media_id=request.match_info.get("media_id", ""),
            )
            if item is None:
                return web.json_response(payload or {"ok": False}, status=status)
            try:
                body = item.path.read_bytes()
            except OSError:
                return web.json_response({"ok": False, "error": "not found"}, status=404)
            return web.Response(body=body, content_type=item.mime)

        app.router.add_get("/health", health)
        app.router.add_post("/reply", reply)
        app.router.add_get("/media/{media_id}", media)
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
            "whatsapp relay starting (allowlist=%d always=%d triggers=%d senders=%d poll=%.1fs, $0 AI)",
            len(self.rcfg.allowed_jids),
            len(self.rcfg.always_jids),
            len(self.rcfg.trigger_names),
            len(self.rcfg.allowed_senders),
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
