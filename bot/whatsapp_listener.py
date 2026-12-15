"""WhatsApp polling listener — bridges the 'עוזר אישי' group into cursor-agent.

Why no LLM/MCP for the polling layer?
-------------------------------------
The whatsapp MCP (~/tools/whatsapp-mcp/whatsapp-mcp-server) is just a thin
FastMCP wrapper around two things:
  1) sqlite reads from whatsapp-bridge/store/messages.db, and
  2) HTTP POSTs to the Go bridge on http://localhost:8080/api.

Going through cursor-agent every 30s just to poll would burn tokens for no
reason. Instead we hit those primitives directly here. cursor-agent is only
invoked once we've decided a message is actually for the bot — that's where
the LLM value is.

Lifecycle per message:
  1. Poll messages.db for rows with timestamp > last_seen_ts in the target
     group.
  2. For each candidate, advance the watermark (monotonic) to its timestamp.
  3. Skip if (msg_id already processed) OR (content doesn't contain the
     trigger word anywhere).
  4. Strip the trigger (and surrounding punctuation/whitespace) from
     wherever it appears in the message, run cursor-agent (resume the chat
     if we have a non-stale session), capture the new chat_id, send the
     reply via the bridge HTTP API in <=4000-char chunks.
  5. Best-effort mark the bridge's stored copy of our reply as processed.
     In practice the current bridge (whatsapp-mcp/whatsapp-bridge/main.go
     v0.1) does NOT persist outgoing messages from /api/send into
     messages.db — only incoming events from whatsmeow are stored. The
     dedup pass is defensive in case that changes upstream, plus it'd
     also catch messages User sends himself from another linked device.

Caveat: because the user's own messages and the bot's own messages would both
appear with `is_from_me=1` if/when the bridge starts persisting outgoing
sends, we cannot rely on `is_from_me` as a discriminator. The trigger
prefix + per-msg_id dedup table do all the heavy lifting.

Owner gate: when `whatsapp_owner_only` is on (default), only `is_from_me=1`
messages may wake the bot. Others typing the trigger stay silent.

Listen-all: when `whatsapp_listen_all` is on, a second poll watches EVERY
chat for User typing the trigger word (DMs + other groups). Auto voice/media
stay limited to WHATSAPP_GROUPS. `whatsapp_exclude_groups` blocks specific
JIDs (the work assistant group on the personal box).

Session reset is purely time-based: if `session_started_at` is older than
`whatsapp_session_ttl_hours` (default 48h), we drop the chat_id and the next
message starts a fresh cursor-agent chat.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from bot.agent_runner import (
    AgentCancelled,
    AgentRunError,
    AgentTimeout,
    active_run_count,
    reap_orphan_mcp_servers,
    run_agent,
    track_delivery,
)
from bot import channel_memory
from bot.config import Config
from bot.cost_tracker import format_action_cost_footer, format_quick_cost_summary
from bot.db import DB
from bot.model_router import resolve_model

log = logging.getLogger(__name__)

# The transcribe-audio runner (python + script) is resolved per-box in
# bot.config (env override → on-disk candidate → canonical /opt path) and read
# from cfg.transcribe_python / cfg.transcribe_script. It lives in a dedicated
# venv so its heavy ctranslate2/faster-whisper deps stay out of the bot
# process. See .cursor/skills/transcribe-audio/SKILL.md.
# Hard cap on a single CPU transcription run. ivrit-ai-large-v3-turbo @ int8
# does ~2-3x realtime on 2 vCPU, so 6 min covers ~2-3 min of audio. Anything
# longer is almost certainly the user dictating a doc — we'll tell them to
# split it up.
TRANSCRIBE_TIMEOUT_SEC = 60 * 6

# WhatsApp's hard text limit for a single message is 65_536 chars, but in
# practice anything over a few thousand renders awkwardly on phones and the
# bridge sometimes truncates silently. Chunk on paragraph boundaries with a
# generous cap.
MAX_CHUNK_CHARS = 3500

# Per-attempt cap for cursor-agent. WhatsApp users will lose patience long
# before Slack users. 12min keeps us decisive.
AGENT_TIMEOUT_SEC = 60 * 12
# If a run takes longer than this (e.g. heavy scraping or temporary 429 retries),
# send a single lightweight heads-up so the user knows the bot is still alive.
SLOW_RUN_NOTICE_SEC = 90


def _format_user_error(exc: BaseException) -> str:
    """Turn raw agent/harness exceptions into concise, actionable Hebrew messages."""
    raw = str(exc or "").strip()
    low = raw.lower()
    if any(tok in low for tok in ("429", "resource_exhausted", "spending cap", "rate-limited", "rate limit")):
        return (
            "⚠️ נתקלתי בהגבלת קצב זמנית של Gemini (429). "
            "אם כבר התחלתי לבצע פעולה (כמו עדכון הזמנה), כדאי לבדוק לפני שמנסים שוב. "
            "נסה שוב בעוד דקה."
        )
    if any(tok in low for tok in ("code -15", "sigterm", "ws close code 1006", "exited unexpectedly")):
        return (
            "⚠️ השירות אותחל באמצע הטיפול בבקשה ולכן לא הספקתי להחזיר תשובה. "
            "אם ביקשת פעולה שמשנה משהו (כמו הזמנה), כדאי לבדוק אם היא כבר התבצעה לפני שמנסים שוב."
        )
    # Strip noisy multi-line harness stderr dumps before showing a short error.
    headline = raw.split("Harness stderr:", 1)[0].strip() or raw
    headline = re.sub(r"\s+", " ", headline)
    if len(headline) > 220:
        headline = headline[:217] + "..."
    return f"⚠️ שגיאה בעיבוד הבקשה: `{headline}`"
# Meitav + pension clearinghouse. Answered by the pull script, not the agent:
# the agent was spending the whole 12 minutes on card scrapes and then dying.
_FUNDS_GROUP_JID = os.environ.get("FUNDS_GROUP_JID", "")
_FUNDS_RE = re.compile(r"מיטב|מסלקה|פנסי|השתלמות|כספים|סטטוס|תבדוק שוב")



def _is_bot_status_check(user_text: str) -> bool:
    t = (user_text or "").strip().lower().rstrip("?!.")
    return t in {"סטטוס בוט", "סטטוס הבוט", "bot status", "status"}


def _format_bot_status(cfg: Config, db: DB) -> str:
    import datetime as _dt
    lines = [
        "🤖 *סטטוס עוזר אישי*",
        f"• מנוע: `{cfg.agent_cli}` | מהיר: `{cfg.gemini_model_fast}` | עמוק: `{cfg.gemini_model}`",
    ]
    try:
        tasks = db.list_active()
        lines.append(f"• משימות מתוזמנות פעילות: {len(tasks)}")
    except Exception:
        pass
    # Memory summary
    rules_dir = cfg.rules_dir
    if rules_dir.is_dir():
        mem_bits = []
        for p in sorted(rules_dir.glob("*.md")):
            try:
                sz = p.stat().st_size
                if sz > 300:
                    mem_bits.append(f"{p.stem} ({sz/1024:.1f}KB)")
            except OSError:
                pass
        if mem_bits:
            lines.append("• זיכרון: " + ", ".join(mem_bits[:6]))
    # Recent runs summary from agent_runs.jsonl
    audit = cfg.data_dir / "agent_runs.jsonl"
    if audit.exists():
        try:
            cutoff = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=7)).isoformat()
            recs = [
                json.loads(ln)
                for ln in audit.read_text(encoding="utf-8").splitlines()[-200:]
                if ln.strip()
            ]
            recent = [r for r in recs if (r.get("ts") or "") >= cutoff]
            if recent:
                ok_n = sum(1 for r in recent if r.get("status") == "ok")
                err_n = sum(1 for r in recent if r.get("status") == "error")
                durs = [float(r["duration_sec"]) for r in recent if r.get("duration_sec") is not None]
                avg_d = sum(durs) / len(durs) if durs else 0.0
                lines.append(f"• 7 ימים אחרונים: {len(recent)} ריצות ({ok_n} ✅, {err_n} ⚠️), ממוצע {avg_d:.1f}s")
        except Exception:
            pass
    try:
        lines.append(format_quick_cost_summary(cfg.data_dir))
    except Exception:
        pass
    return "\n".join(lines)

def _is_funds_check(chat_jid: str, group_name: str, text: str) -> bool:
    in_group = chat_jid == _FUNDS_GROUP_JID or group_name in (
        "עוזר אישי",
        "עוזר אישי - כסף",
    )
    body = (text or "").strip()
    if not in_group or not body or len(body) > 80:
        return False
    return _FUNDS_RE.search(body) is not None

# How long to wait between reply chunks so they arrive in order on the
# recipient's phone (the bridge fires them sequentially but WhatsApp's own
# fan-out is best-effort).
CHUNK_GAP_SEC = 0.4

# After sending, how long to wait for the bridge to flush our outgoing
# message into messages.db before we look it up to mark it processed.
OUTGOING_FLUSH_WAIT_SEC = 1.5

# Shown on the user's own message while the agent runs. Not a chat reply.
THINKING_EMOJI = "🤖"

# Tag prefixed to every outgoing bot message so User can tell at a glance
# (in a busy WhatsApp group) which messages are from the bot vs from
# people. Only prefixed to the first chunk of a multi-chunk reply, and
# also prefixed to error/status messages sent via _send_safe.
#
# This is independent of the trigger word — it's just a visual marker.
# The polling loop's self-trigger safety relies on:
#   (a) the upstream bridge currently does not persist outgoing /api/send
#       messages into messages.db, so the next poll won't see our own reply;
#   (b) even if that changes, _handle_message pre-marks every is_from_me=1
#       row produced during this handler run (ack + reply chunks) as
#       processed right after the last send;
#   (c) the per-msg_id `wa_processed` table is the final dedup gate.
BOT_REPLY_TAG = "עוזר אישי:"

# Channel-memory keys where bare voice notes must NOT auto-wake the bot
# (family chats: same rationale as images — casual voice spam). Wake word
# in a caption, or a WhatsApp reply-to-bot, still triggers transcription.
NO_VOICE_AUTO_CHANNEL_KEYS = frozenset(k.strip() for k in os.environ.get("NO_VOICE_AUTO_CHANNELS", "").split(",") if k.strip())


def _voice_auto_allowed(channel_key: str | None) -> bool:
    """False for family/chat channels where bare voice notes stay silent."""
    return (channel_key or "") not in NO_VOICE_AUTO_CHANNEL_KEYS


# Synthetic session key for the listen-all discover watermark (not a real JID).
DISCOVER_SESSION_JID = "__wa_discover__"

# Characters trimmed from around the trigger word when extracting the
# user's actual message. Whitespace, common separators, and Hebrew/English
# punctuation that people naturally type around a vocative ("שמעון, …" or
# "…, שמעון" or "שמעון - …"). Question marks and other end-of-sentence
# punctuation that carry meaning are intentionally NOT in this set.
TRIGGER_STRIP_CHARS = " \t-:–—,.\n\r"

_HEBREW_RE = re.compile(r"[\u0590-\u05FF]")
# First-person planning the model writes before the actual reply. Only used
# to drop a Latin preamble when the rest of the message is the Hebrew answer.
_NARRATION_RE = re.compile(
    r"\b(I['’]ll|I will|let me|looking up|updating|sending a|channel memory|"
    r"whatsapp reply)\b",
    re.IGNORECASE,
)
# Planning sentences the model glues onto the real reply, including ones that
# open with a Hebrew name ("התחתית order likely matches…").
_PLAN_SENTENCE_RE = re.compile(
    r"\b(I['’]ll|I will|let me|looking up|updating|sending a|channel memory|"
    r"whatsapp reply|retrying|extracting|already-logged|likely matches|"
    r"then replying|updating memory|order likely)\b",
    re.IGNORECASE,
)
# Cut after the model announces it is done planning.
# Hebrew process sentences the model pastes into the WhatsApp body
# ("מתחיל לוגין… שומר כדי שההמשך לא ילך לאיבוד"). The result stays.
_HE_PROCESS_RE = re.compile(
    r"^(?:אני\s+)?"
    r"(?:מתחיל|שולח |שומר|בודק|מאמת|אמצא|אתמלל|אשמור|אשלח|מחכה|מתחבר|מכין|"
    r"אעדכן|אזכור|התמלול כבר מוכן|הקוד הגיע|מאמת אותו|"
    r"אחפש|אבדוק|אפתח|אקרא|אשווה|אוסיף|אתחבר|אכנס|"
    r"אבחר|אביא|אלך|אנסה|אשאל|אסתכל|אריץ|אמשוך|"
    r"אחשב|אבנה|אכתוב|אחזור|אתחיל|אכין|אחכה|אראה)"
)
# A line that is only this marker ends the notes. The listener sends what follows.
_REPLY_MARKER_RE = re.compile(r"(?m)^---\s*$")


def _split_sentences(text: str) -> list[str]:
    """Split on sentence punctuation without breaking a decimal like 13.90."""
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        buf.append(ch)
        prev_digit = i > 0 and text[i - 1].isdigit()
        next_digit = i + 1 < len(text) and text[i + 1].isdigit()
        if ch in ".!?" and not prev_digit and not next_digit:
            j = i + 1
            while j < len(text) and text[j].isspace():
                j += 1
            if j == len(text) or j > i + 1 or not text[j].isdigit():
                piece = "".join(buf).strip()
                if piece:
                    parts.append(piece)
                buf = []
                i = j
                continue
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _drop_hebrew_process(text: str) -> str:
    """Remove process sentences when a real Hebrew answer remains."""
    parts = _split_sentences(text)
    if len(parts) < 2:
        return text
    kept = [part for part in parts if not _HE_PROCESS_RE.match(part)]
    if len(kept) == len(parts):
        return text
    rest = " ".join(kept).strip()
    if rest and _HEBREW_RE.search(rest):
        return rest
    return text


_REPLY_CUT_RE = re.compile(
    r"(?:then\s+)?replying\s+in\s+Hebrew\.?\s*|"
    r"then\s+sending\s+(?:a\s+)?short\s+WhatsApp\s+reply\.?\s*|"
    r"WhatsApp\s+reply\.\s*",
    re.IGNORECASE,
)


_NOOP_REPLY_RE = re.compile(
    r"^\s*(?:SILENT|SKIP|NO[_\s-]?REPLY|NOOP|שקט|אין\s*חדש)\s*[.!]?\s*$",
    re.IGNORECASE,
)
_SILENT_INTENT_RE = re.compile(
    r"(reply(?:ing)?\s+`?SILENT`?|then\s+`?SILENT`?|"
    r"updating\s+`?last_checked`?|nothing new since|no new \w+ since)",
    re.IGNORECASE,
)


_TRANSCRIBE_ASK_RE = re.compile(
    r"(תתמלל|תמליל|תמלל|transcribe)",
    re.IGNORECASE,
)


def wants_recent_transcripts(text: str) -> bool:
    """True when the user asked to transcribe voice notes already in the chat."""
    return bool(_TRANSCRIBE_ASK_RE.search(text or ""))


def _owner_gate_blocks(cfg: object, chat_jid: str, is_from_me: bool) -> bool:
    """True when this message must not wake the bot.

    User (is_from_me) always passes. Other people pass only in groups listed
    in whatsapp_owner_except_groups, and only when owner_only is on.
    """
    if is_from_me or not getattr(cfg, "whatsapp_owner_only", True):
        return False
    excepted = getattr(cfg, "whatsapp_owner_except_groups", None)
    if isinstance(excepted, (set, frozenset)) and chat_jid in excepted:
        return False
    return True


def _is_noop_whatsapp_reply(text: str) -> bool:
    """True when the agent means 'post nothing'.

    A plan that ends in SILENT is still silence. Posting that plan is the leak.
    """
    t = (text or "").strip()
    if not t:
        return True
    if _NOOP_REPLY_RE.match(t):
        return True
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    if any(_NOOP_REPLY_RE.match(ln) for ln in lines):
        return True
    if re.search(r"(?i)(?:^|[\s.])(?:SILENT|SKIP|NOOP|שקט)[.!]?\s*$", t):
        if not _HEBREW_RE.search(t) or _SILENT_INTENT_RE.search(t):
            return True
    if not _HEBREW_RE.search(t) and _SILENT_INTENT_RE.search(t):
        return True
    return False


def _latin_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z]", text))


def _is_plan_sentence(sentence: str) -> bool:
    """True for an English planning sentence, even if it starts with a Hebrew name."""
    if not _PLAN_SENTENCE_RE.search(sentence):
        return False
    return _latin_count(sentence) >= len(_HEBREW_RE.findall(sentence))


def _strip_thinking_preamble(text: str) -> str:
    """Drop planning the model prepends to a Hebrew WhatsApp reply.

    The plan is often several sentences glued on with no space ("lunch.Retrying",
    "Hebrew.Wolt …") and the first sentence can start with a Hebrew place name.
    A pure English reply is left alone.
    """
    if not text:
        return text
    marked = _REPLY_MARKER_RE.split(text)
    if len(marked) >= 2 and marked[-1].strip():
        return marked[-1].strip()
    cuts = list(_REPLY_CUT_RE.finditer(text))
    if cuts:
        rest = text[cuts[-1].end() :].lstrip()
        if rest and _HEBREW_RE.search(rest):
            return _drop_hebrew_process(rest)
    parts = re.split(r"(?<=[.!?])(?=\S)", text)
    drop = 0
    for part in parts:
        if _is_plan_sentence(part):
            drop += 1
            continue
        break
    if drop:
        rest = "".join(parts[drop:]).lstrip()
        if rest and _HEBREW_RE.search(rest):
            return _drop_hebrew_process(rest)
    m = _HEBREW_RE.search(text)
    if m is None or m.start() == 0:
        return _drop_hebrew_process(text)
    prefix = text[: m.start()]
    if len(prefix.strip()) < 20 or not _NARRATION_RE.search(prefix):
        return _drop_hebrew_process(text)
    rest = text[m.start() :].lstrip()
    return _drop_hebrew_process(rest or text)


def _is_uncaptioned_media_placeholder_body(content: str) -> bool:
    """True when the bridge stored only a synthetic body, not user-typed text.

    Uncaptioned PDFs/images often arrive as ``<document>`` or ``[document]``
    instead of an empty string. Those must use the media follow-up path, not
    the trigger-word path (``_extract_trigger_payload`` would return None).
    """
    c = (content or "").strip()
    if not c:
        return True
    low = c.lower()
    if low in (
        "<document>", "[document]", "<image>", "[image]", "<video>", "[video]",
    ):
        return True
    if len(c) <= 24 and c.startswith("[") and c.endswith("]"):
        inner = c[1:-1].lower()
        if inner in ("document", "image", "video", "sticker"):
            return True
    return False


def _following_image(rows: list, current, sender: str, window_sec: float = 120) -> object | None:
    """Image the same sender sent just after a text trigger.

    WhatsApp stores the caption and the photo as two rows. The photo has no
    caption, so the listener would otherwise skip it.
    """
    seen = False
    try:
        cur_ts = datetime.fromisoformat(str(current["timestamp"]))
    except ValueError:
        return None
    for row in rows:
        if row["id"] == current["id"]:
            seen = True
            continue
        if not seen:
            continue
        if (row["sender"] or "") != (sender or ""):
            continue
        if (row["media_type"] or "").strip() != "image":
            continue
        if not _is_uncaptioned_media_placeholder_body(row["content"] or ""):
            continue
        try:
            ts = datetime.fromisoformat(str(row["timestamp"]))
        except ValueError:
            continue
        delta = (ts - cur_ts).total_seconds()
        if delta < 0 or delta > window_sec:
            continue
        return row
    return None


def _extract_trigger_payload(content: str, trigger: str) -> str | None:
    """Look for `trigger` anywhere in `content` and return the rest.

    Returns:
      - None if the trigger isn't present at all (caller should skip).
      - "" if the trigger was the only content (caller should skip with
        a "empty payload" log line).
      - The remaining message with surrounding separator chars trimmed
        from the gap left by the removed trigger.

    Examples (trigger="עוזרי"):
      "עוזרי מה השעה?"     -> "מה השעה?"
      "עוזרי, תזכיר לי X" -> "תזכיר לי X"
      "תזכיר לי X, עוזרי"  -> "תזכיר לי X"
      "עוזרי"              -> ""
      "מה השעה?"           -> None
    """
    if not trigger:
        return None
    idx = content.find(trigger)
    if idx == -1:
        return None
    before = content[:idx].rstrip(TRIGGER_STRIP_CHARS)
    after = content[idx + len(trigger):].lstrip(TRIGGER_STRIP_CHARS)
    if before and after:
        return f"{before} {after}"
    return before or after


def _format_elapsed_he(seconds: float) -> str:
    """Format elapsed seconds for live progress in Hebrew, e.g. 'רץ 45 שנ׳' or 'רץ 1:20 דק׳'."""
    s = int(seconds)
    if s < 60:
        return f"רץ {s} שנ׳"
    m = s // 60
    rem_s = s % 60
    return f"רץ {m}:{rem_s:02d} דק׳"


def _preview_tool_args_short(args: Any) -> str:
    """Short single-line preview of tool arguments."""
    if not args:
        return ""
    if isinstance(args, dict):
        parts: list[str] = []
        for k, v in args.items():
            if isinstance(v, (str, int, float, bool)) or v is None:
                vs = str(v).replace("\n", " ").strip()
                if len(vs) > 30:
                    vs = vs[:29] + "…"
                parts.append(f"{k}={vs}")
            else:
                parts.append(f"{k}=…")
            if len(", ".join(parts)) > 60:
                break
        return ", ".join(parts)
    return str(args)[:60]


class WhatsAppProgressTracker:
    """Tracks an in-flight WhatsApp agent run and edits the ACK message with live progress."""

    def __init__(
        self,
        listener: "WhatsAppListener",
        chat_jid: str,
        ack_msg_id: str | None,
        base_ack_text: str = "",
        update_interval_sec: float = 4.0,
    ) -> None:
        self.listener = listener
        self.chat_jid = chat_jid
        self.ack_msg_id = ack_msg_id
        self.base_ack_text = base_ack_text
        self.update_interval_sec = update_interval_sec

        self.started = time.monotonic()
        self.current_step: str = ""
        self._tool_names: dict[str, str] = {}
        self._last_assistant_preview: str = ""
        self._dirty = False
        self._stopped = False
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if not self.ack_msg_id or self.ack_msg_id == "ok":
            return
        self._task = asyncio.create_task(self._loop(), name=f"wa-progress-{self.chat_jid}")

    def stop(self) -> None:
        self._stopped = True
        if self._task and not self._task.done():
            self._task.cancel()

    async def rewind_ack(self) -> None:
        """Drop the live step so a thinking preview cannot stay in the chat."""
        if not self.ack_msg_id or self.ack_msg_id == "ok":
            return
        try:
            await self.listener._edit_message(
                self.chat_jid,
                self.ack_msg_id,
                f"{BOT_REPLY_TAG} {self.base_ack_text}",
            )
        except Exception:
            log.debug("ack rewind failed", exc_info=True)

    def set_step(self, step: str) -> None:
        if not step or step == self.current_step:
            return
        self.current_step = step
        self._dirty = True

    def handle_event(self, ev: dict[str, Any]) -> None:
        """Parse streaming agent events and update current_step."""
        try:
            etype = ev.get("type")
            subtype = ev.get("subtype")

            if etype == "system" and subtype == "init":
                return

            msg = ev.get("message") or {}
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                content = []

            if etype == "assistant":
                for c in content:
                    if not isinstance(c, dict):
                        continue
                    ctype = c.get("type")
                    if ctype == "text":
                        if self._last_assistant_preview != "draft":
                            self._last_assistant_preview = "draft"
                            self.set_step("מנסח תשובה")
                    elif ctype == "tool_use":
                        name = c.get("name") or "tool"
                        use_id = c.get("id")
                        if isinstance(use_id, str):
                            self._tool_names[use_id] = name
                        args_prev = _preview_tool_args_short(c.get("input"))
                        if args_prev:
                            self.set_step(f"מריץ {name} ({args_prev})")
                        else:
                            self.set_step(f"מריץ {name}")
                return

            if etype == "user":
                for c in content:
                    if not isinstance(c, dict) or c.get("type") != "tool_result":
                        continue
                    use_id = c.get("tool_use_id")
                    tool = self._tool_names.get(use_id, "פעולה") if isinstance(use_id, str) else "פעולה"
                    is_err = bool(c.get("is_error"))
                    if is_err:
                        self.set_step(f"שגיאה ב-{tool}")
                    else:
                        self.set_step(f"סיים {tool}")
                return
        except Exception:
            log.debug("wa progress handle_event failed", exc_info=True)

    async def _loop(self) -> None:
        last_rendered_sec = -1
        while not self._stopped:
            try:
                await asyncio.sleep(self.update_interval_sec)
                if self._stopped:
                    break

                elapsed = time.monotonic() - self.started
                elapsed_sec = int(elapsed)

                # Render if dirty or at least 4s elapsed since last render
                if not self._dirty and (elapsed_sec - last_rendered_sec < 4):
                    continue

                last_rendered_sec = elapsed_sec
                self._dirty = False

                time_str = _format_elapsed_he(elapsed)
                if self.current_step:
                    body = f"{BOT_REPLY_TAG} {self.base_ack_text} ({time_str})\n\n⏳ {self.current_step}"
                else:
                    body = f"{BOT_REPLY_TAG} {self.base_ack_text} ({time_str})"

                await self.listener._edit_message(self.chat_jid, self.ack_msg_id, body)
            except asyncio.CancelledError:
                break
            except Exception:
                log.debug("wa progress render loop exception", exc_info=True)


def _now_utc_str() -> str:
    """ISO-8601 UTC with microsecond precision, matching how the bridge
    writes timestamps into messages.db."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")


def resolve_group_jid(messages_db: Path, name: str) -> str | None:
    """Resolve a WhatsApp group *name* to its JID via the bridge `chats` table.

    Returns the most-recently-active match (group names aren't guaranteed
    unique), or None if the DB is missing/unreadable or no group with that name
    exists yet. The bridge's cached `chats.name` lags a fresh rename until it
    re-syncs group metadata, so a name that doesn't resolve now may resolve on
    a later poll — callers re-try. Whitespace is trimmed on both sides.
    """
    name = (name or "").strip()
    if not name or not messages_db.exists():
        return None
    try:
        with sqlite3.connect(
            f"file:{messages_db}?mode=ro", uri=True, timeout=5.0
        ) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT jid, name FROM chats WHERE jid LIKE '%@g.us' "
                "ORDER BY last_message_time DESC"
            ).fetchall()
    except sqlite3.Error as e:
        log.warning("group-name resolution failed for %r: %s", name, e)
        return None
    matches = [r["jid"] for r in rows if (r["name"] or "").strip() == name]
    if not matches:
        return None
    if len(matches) > 1:
        log.warning(
            "group name %r matches %d chats; using most recent (%s)",
            name, len(matches), matches[0],
        )
    return matches[0]


# A resumed cursor-agent chat replays every prior tool call and edit. A
# coding turn blows that past ~100KB, and the next one-line follow-up then
# spends minutes re-reading it. Channel memory already holds the durable
# אמלק, so once the transcript is heavy we drop the chat id and start fresh.
RESUME_MAX_BYTES = 64 * 1024
RESUME_MAX_USER_TURNS = 6
AG_RESUME_MAX_BYTES = 1_800_000
AG_RESUME_MAX_STEPS = 45


def _cursor_transcript(chat_id: str) -> Path | None:
    root = Path.home() / ".cursor" / "projects"
    if not chat_id or not root.is_dir():
        return None
    matches = list(root.glob(f"*/agent-transcripts/{chat_id}/{chat_id}.jsonl"))
    if not matches:
        return None
    return max(matches, key=lambda p: p.stat().st_mtime)


def _antigravity_session_db(chat_id: str, data_dir: Path | None = None) -> Path | None:
    if not chat_id:
        return None
    base = data_dir or Path("/opt/assistant/bot/data")
    cand = base / "antigravity_sessions" / f"{chat_id}.db"
    if cand.is_file():
        return cand
    return None


def resume_is_heavy(chat_id: str, data_dir: Path | None = None) -> str | None:
    """Why this session should not be resumed, or None if it is still small.

    Checks both Antigravity SDK SQLite sessions and legacy Cursor transcripts.
    Channel memory + recent chat bootstrap preserve context across resets,
    preventing multi-megabyte resumed sessions from burning tokens on every turn.
    """
    ag_db = _antigravity_session_db(chat_id, data_dir=data_dir)
    if ag_db is not None:
        try:
            size = ag_db.stat().st_size
            wal = ag_db.with_name(ag_db.name + "-wal")
            if wal.is_file():
                size += wal.stat().st_size
        except OSError:
            size = 0
        if size > AG_RESUME_MAX_BYTES:
            return f"antigravity db {size // 1024}KB > {AG_RESUME_MAX_BYTES // 1024}KB"
        try:
            with sqlite3.connect(f"file:{ag_db}?mode=ro", uri=True, timeout=2.0) as conn:
                total_steps = int(conn.execute("SELECT count(*) FROM steps").fetchone()[0])
                user_turns = int(
                    conn.execute("SELECT count(*) FROM steps WHERE step_type = 14").fetchone()[0]
                )
            if user_turns >= RESUME_MAX_USER_TURNS:
                return f"antigravity {user_turns} user turns >= {RESUME_MAX_USER_TURNS}"
            if total_steps >= AG_RESUME_MAX_STEPS:
                return f"antigravity {total_steps} steps >= {AG_RESUME_MAX_STEPS}"
        except sqlite3.Error:
            pass
        return None

    path = _cursor_transcript(chat_id)
    if path is None:
        return None
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size > RESUME_MAX_BYTES:
        return f"transcript {size} bytes > {RESUME_MAX_BYTES}"
    turns = 0
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"role": "user"' in line or '"role":"user"' in line:
                    turns += 1
                    if turns > RESUME_MAX_USER_TURNS:
                        return f"{turns} user turns > {RESUME_MAX_USER_TURNS}"
    except OSError:
        return None
    return None


def _is_session_stale(session_started_at: str | None, ttl_hours: float) -> bool:
    if not session_started_at:
        return True
    try:
        started = datetime.fromisoformat(session_started_at)
    except ValueError:
        log.warning("malformed session_started_at=%r → treating as stale", session_started_at)
        return True
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - started > timedelta(hours=ttl_hours)


def _chunk_text(text: str, n: int = MAX_CHUNK_CHARS) -> list[str]:
    """Split on blank-line paragraph boundaries when possible.

    Single oversize paragraphs are still split mid-text rather than dropped —
    a long markdown table or code block beats a silent truncation.
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= n:
        return [text]
    out: list[str] = []
    cur = ""
    for para in text.split("\n\n"):
        piece = para + "\n\n"
        if len(cur) + len(piece) > n and cur:
            out.append(cur.rstrip())
            cur = piece
        else:
            cur += piece
    if cur.strip():
        out.append(cur.rstrip())
    final: list[str] = []
    for chunk in out:
        if len(chunk) <= n:
            final.append(chunk)
            continue
        for i in range(0, len(chunk), n):
            final.append(chunk[i : i + n])
    return final


def _format_history_message(
    row: sqlite3.Row | dict,
    sender_names: dict[str, str],
) -> str | None:
    """Render one bridge message row as a single transcript line.

    Returns None for rows that shouldn't appear in the bootstrap (empty
    bodies for non-media messages, etc).

    Role attribution:
      - is_from_me=1 AND content starts with BOT_REPLY_TAG → "Shimon (you,
        earlier)" (the bot's own previous reply, persisted by the bridge if
        upstream ever flips that switch).
      - is_from_me=1 → "User" (sent from his phone or another linked device).
      - is_from_me=0 → display name from sender_names map if known, else
        "Other (<lid>)" using the raw WhatsApp lid as a stable identifier.

    Media-only rows (voice notes without a caption, images without text) are
    rendered as bracketed placeholders like "[voice]" / "[image]" so the
    agent at least knows *something* was sent at that timestamp.
    """
    ts = (row["timestamp"] or "")[11:16]  # "HH:MM" out of "YYYY-MM-DD HH:MM:SS+TZ"
    content = (row["content"] or "").strip()
    media_type = (row["media_type"] or "").strip() if "media_type" in row.keys() else ""
    is_from_me = bool(row["is_from_me"])

    if is_from_me and content.startswith(BOT_REPLY_TAG):
        role = "Shimon (you, earlier)"
        body = content[len(BOT_REPLY_TAG):].lstrip()
    elif is_from_me:
        role = "User"
        body = content
    else:
        sender = (row["sender"] or "").strip()
        # WhatsApp lids look like "123456789012345@lid" or just the digits;
        # strip the suffix when present so the env-configured name lookup
        # works on the bare number.
        sender_key = sender.split("@", 1)[0] if "@" in sender else sender
        name = sender_names.get(sender_key) or sender_names.get(sender)
        role = name or f"Other ({sender_key or '?'})"
        body = content

    if not body and media_type:
        body = f"[{media_type}]"
    if not body:
        return None
    # Collapse newlines inside a single message so each transcript line stays
    # one line — easier for the agent to parse and cheaper on tokens.
    body = " ".join(body.split())
    return f"[{ts}] {role}: {body}"


def _recent_chat_history(
    messages_db: Path,
    chat_jid: str,
    hours: float,
    *,
    exclude_msg_id: str | None,
    sender_names: dict[str, str],
    max_chars: int,
) -> str:
    """Build a chronological transcript of the last `hours` hours of group
    messages from the bridge's local store, skipping `exclude_msg_id` (the
    current trigger — already rendered separately as the user message).

    Returns "" if bootstrapping is disabled, the DB is missing, or there are
    no messages in window. Trims oldest-first if the rendered text would
    exceed `max_chars`.
    """
    if hours <= 0 or max_chars <= 0:
        return ""
    if not messages_db.exists():
        log.warning("bootstrap: messages.db missing at %s", messages_db)
        return ""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime(
        "%Y-%m-%d %H:%M:%S+00:00"
    )
    try:
        with sqlite3.connect(
            f"file:{messages_db}?mode=ro", uri=True, timeout=5.0
        ) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT id, sender, content, timestamp, is_from_me, media_type
                   FROM messages
                   WHERE chat_jid = ? AND timestamp >= ?
                   ORDER BY timestamp ASC""",
                (chat_jid, cutoff),
            ).fetchall()
    except sqlite3.Error as e:
        log.warning("bootstrap: messages.db read failed: %s", e)
        return ""

    lines: list[str] = []
    for r in rows:
        if exclude_msg_id and r["id"] == exclude_msg_id:
            continue
        line = _format_history_message(r, sender_names)
        if line:
            lines.append(line)
    if not lines:
        return ""

    # Cap total length, dropping oldest lines first.
    total = sum(len(line) + 1 for line in lines)  # +1 for the joining newline
    if total <= max_chars:
        return "\n".join(lines)
    keep: list[str] = []
    running = 0
    for line in reversed(lines):
        cost = len(line) + 1
        if running + cost > max_chars:
            break
        running += cost
        keep.append(line)
    keep.reverse()
    return "\n".join(keep)


def _build_prompt(
    user_text: str,
    *,
    fresh_session: bool,
    source: str = "text",
    prior_context: str = "",
    media_path: str | None = None,
    media_type: str | None = None,
    media_filename: str | None = None,
    group_name: str = "עוזר אישי",
    group_jid: str = "",
    rules_block: str = "",
    tasks_only: bool = False,
) -> str:
    """Wrap the user message with WhatsApp-flavored agent instructions.

    `source` controls a small extra hint for the agent:
      - "text"  : a plain text trigger (current default).
      - "voice" : the body is the transcription of a voice note. The agent
                  should know transcription errors are possible and the user
                  did NOT need to type the trigger prefix.
      - "reply" : the user used WhatsApp's reply-to feature on a previous
                  bot message. Same: no prefix needed.
      - "media" : the user sent a document/image/video without any caption
                  and without using the trigger word. Treated as a "file
                  follow-up" to the recent conversation. `media_path` is
                  the bridge-local path of the downloaded file; the agent
                  is expected to Read it.

    `prior_context` is an optional pre-rendered transcript of the recent
    group conversation, used to bootstrap a fresh session so the agent has
    context the previous (now-discarded) cursor-agent session would have
    held. Only meaningful when `fresh_session=True`.
    """
    if fresh_session:
        preamble_parts = [
            f"WhatsApp reply in '{group_name}'"
            + (f" (JID {group_jid})." if group_jid else "."),
            "Keep replies concise for phone: short lines, *bold* headings/totals,"
            " tasteful emojis (max 1/bullet), no `#` headers/tables/code fences,"
            " URLs on their own line. Do NOT prepend 'עוזר אישי:'.",
            "Output ONLY the final WhatsApp reply after a line containing `---`"
            " (everything before `---` is private notes and dropped). Start the"
            " message with the result, never process narration.",
            f"Scheduling: use `schedule_task` with whatsapp_group={group_jid!r}"
            " (or another named group); use `snooze_task`/`unsnooze_task` for task snoozes.",
            "On-demand skills (read `.cursor/skills/<name>/SKILL.md` ONLY if needed):"
            " shared-tasks, aliexpress-cart, grocery-basket (Wolt/Shufersal), text-to-speech"
            " (keep default `--backend auto`), transcribe-audio, calendar-triage,"
            " expense-tracking, iherb, travel-planning.",
        ]
    else:
        preamble_parts = [
            f"Follow-up WhatsApp message in '{group_name}'"
            + (f" (JID {group_jid})." if group_jid else "."),
            "Reply concisely for phone after `---` (no 'עוזר אישי:' prefix, result first).",
        ]
    if source == "voice":
        preamble_parts.append(
            "This message was transcribed from a WhatsApp voice note via"
            " ivrit-ai whisper. Minor transcription errors (missed words,"
            " name spellings) are possible; use judgment if something looks"
            " garbled."
        )
    elif source == "reply":
        preamble_parts.append(
            "The user replied directly to your previous message in this group"
            " (WhatsApp 'reply to' feature). No trigger prefix is needed in"
            " that case — treat this as a normal follow-up."
        )
    elif source == "media":
        if user_text.strip():
            preamble_parts.append(
                "The user addressed you and attached a file. Their text is"
                " in the user message below. The file is on the bot host at"
                " the path shown there — Read it directly (PDFs, images, and"
                " most text-bearing formats are supported by your Read tool)."
            )
        else:
            preamble_parts.append(
                "The user just sent a file in WhatsApp without any caption and"
                " without using the trigger word. The listener auto-treats"
                " uncaptioned media in this group as a continuation of the"
                " current conversation with you (e.g. answering a previous"
                " 'send me the document' from you). Use the recent group"
                " transcript above to figure out what the user expects you to"
                " do with it; if it isn't clear, ask. The downloaded file is"
                " available locally at the path shown in the user message"
                " below — Read it directly (PDFs, images, and most text-bearing"
                " formats are supported by your Read tool)."
            )
    if fresh_session:
        if prior_context:
            preamble_parts.append(
                "This is a fresh cursor-agent session, but the bot has been"
                " active in this WhatsApp group before. The transcript below"
                " is a verbatim extract of recent group messages from the"
                " bridge's local store, oldest-first, so you have context for"
                " the user's new message. Treat it as background — do NOT"
                " quote it back at the user, do NOT respond to old messages"
                " in it, only use it to understand the situation. Lines"
                " labelled 'Shimon (you, earlier)' are your own previous"
                " replies."
            )
        else:
            preamble_parts.append(
                "This is the start of a fresh session — assume no prior context"
                " unless the user supplies it."
            )
    if tasks_only:
        preamble_parts.append(
            "This chat is tasks-only. Use add_task, list_tasks, complete_task, "
            "snooze_task, unsnooze_task, and list_task_snoozes. Other tools are "
            "refused by the runtime, including schedule_task, Gmail, calendar, "
            "and shopping. Read `.cursor/skills/shared-tasks/SKILL.md`."
        )
    preamble = " ".join(preamble_parts)

    if source == "media":
        # The agent gets the file metadata + path as the "user message" body
        # since there's no actual text from the user. We deliberately keep
        # this terse — the preamble already explained the auto-trigger.
        media_lines = [
            f"The user attached a {media_type or 'file'}"
            + (f" (original filename: {media_filename})" if media_filename else "")
            + ".",
        ]
        if media_path:
            media_lines.append(f"Local path on the bot host: {media_path}")
        else:
            media_lines.append(
                "(The file failed to download — apologize and ask the user"
                " to resend it.)"
            )
        if user_text.strip():
            media_lines.append(f"What they wrote: {user_text.strip()}")
        user_block = "\n".join(media_lines)
    else:
        user_block = user_text

    # Inject durable channel memory on fresh sessions (resumed turns already
    # have it in context — re-pasting 7KB on every follow-up wastes tokens).
    mem = f"\n\n{rules_block}" if (rules_block and fresh_session) else ""
    if prior_context and (fresh_session or source == "media"):
        return (
            f"{preamble}{mem}\n\n"
            f"Recent group conversation (verbatim, background only):\n"
            f"{prior_context}\n\n"
            f"User message:\n{user_block}"
        )
    return f"{preamble}{mem}\n\nUser message:\n{user_block}"


class WhatsAppListener:
    """Multi-group polling listener. One instance per bot process; polls every
    group in `cfg.whatsapp_groups` (sessions, watermarks and dedup are all
    keyed per chat_jid, so the groups are fully independent)."""

    def __init__(self, cfg: Config, db: DB) -> None:
        self.cfg = cfg
        self.db = db
        # Configured group specs (JIDs and/or names) and their resolution.
        # `_groups` maps every resolved jid -> display name. Name specs that
        # haven't resolved yet (bridge metadata lag) live in `_pending_names`
        # and are retried each poll. `_resolved_names` skips re-lookups.
        self._configured: tuple[str, ...] = tuple(cfg.whatsapp_groups)
        self._groups: dict[str, str] = {}
        self._resolved_names: set[str] = set()
        self._pending_names: list[str] = []
        self._initialized: set[str] = set()  # jids whose watermark row exists
        # Channel-memory bookkeeping: jid -> human label and jid -> filename key.
        self._labels: dict[str, str] = {}
        self._keys: dict[str, str] = {}
        # Listen-all chats (not in WHATSAPP_GROUPS). Trigger-only, no media poll.
        self._adhoc_names: dict[str, str] = {}
        self._chat_locks: dict[str, asyncio.Lock] = {}
        # Latest in-flight _handle_message task per chat, so new triggers chain
        # after it. Without this, two messages in the same poll (e.g. voice
        # then a follow-up text) can start tasks in random order and the text
        # run may hold the lock while voice still needs to transcribe.
        self._wa_chain_tail: dict[str, asyncio.Task[None] | None] = {}
        self._http = httpx.AsyncClient(
            base_url=cfg.whatsapp_bridge_url,
            timeout=httpx.Timeout(10.0, connect=5.0),
        )

    def _lock(self, chat_jid: str) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_jid)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_jid] = lock
        return lock

    def _chat_name(self, jid: str) -> str | None:
        """Best-effort display name for a JID from the bridge chats table."""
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

    def _resolve_groups(self) -> None:
        """(Re)resolve configured group specs to JIDs. Idempotent; called every
        poll so late-syncing renames get picked up without a restart.

        JID specs are used as-is, with the display name backfilled from the
        chats table once the bridge knows it. Name specs are looked up and
        retried until they resolve.
        """
        pending: list[str] = []
        changed = False
        for spec in self._configured:
            if "@" in spec:
                # JID spec — keep refreshing the display name until it's known.
                cur = self._groups.get(spec)
                if cur is None or cur == spec:
                    name = self._chat_name(spec)
                    self._groups[spec] = name or spec
                    if name or cur is None:
                        log.info("whatsapp group: %s (%s)", name or spec, spec)
                changed |= self._register_channel(spec, self._groups[spec], spec)
                continue
            if spec in self._resolved_names:
                continue
            jid = resolve_group_jid(self.cfg.whatsapp_messages_db, spec)
            if jid:
                self._groups[jid] = spec
                self._resolved_names.add(spec)
                log.info("whatsapp group resolved by name: %r -> %s", spec, jid)
                changed |= self._register_channel(jid, spec, spec)
            else:
                pending.append(spec)
        if pending != self._pending_names:
            if pending:
                log.warning(
                    "whatsapp: %d group name(s) not yet resolvable (bridge "
                    "metadata lag — will retry each poll): %s",
                    len(pending), ", ".join(repr(s) for s in pending),
                )
            self._pending_names = pending
        if changed:
            self._write_channel_index()

    def _register_channel(self, jid: str, name: str, spec: str) -> bool:
        """Set up channel-memory bookkeeping + files for a newly-seen jid.
        Returns True if this jid was newly registered (so the caller rewrites
        the index). Idempotent per jid."""
        if jid in self._keys:
            return False
        explicit = self.cfg.whatsapp_group_labels.get(spec)
        display = explicit or channel_memory.channel_label(name) or jid
        key = channel_memory.channel_key(name, jid, explicit)
        self._labels[jid] = display
        self._keys[jid] = key
        try:
            channel_memory.ensure_files(self.cfg.rules_dir, key, display)
        except OSError as e:
            log.warning("channel memory: ensure_files failed for %s: %s", jid, e)
        log.info("channel memory: %s -> %s.md", display, key)
        return True

    def _write_channel_index(self) -> None:
        channels = {
            jid: {
                "name": self._groups.get(jid) or self._adhoc_names.get(jid, jid),
                "label": self._labels.get(jid, jid),
                "file": str(channel_memory.channel_file(
                    self.cfg.rules_dir, self._keys[jid]
                )),
            }
            for jid in self._keys
        }
        try:
            channel_memory.write_index(self.cfg.rules_dir, channels)
        except OSError as e:
            log.warning("channel memory: write_index failed: %s", e)

    def _rules_block(self, chat_jid: str) -> str:
        """Render the channel-memory block injected into the prompt for
        `chat_jid` (global + this channel + other-channel index). Empty if
        memory isn't set up for this group."""
        key = self._keys.get(chat_jid)
        if not key:
            return ""
        others = [
            {
                "label": self._labels.get(j, j),
                "file": str(channel_memory.channel_file(
                    self.cfg.rules_dir, self._keys[j]
                )),
            }
            for j in self._keys
            if j != chat_jid
        ]
        try:
            return channel_memory.load_for_prompt(
                self.cfg.rules_dir, key, self._labels.get(chat_jid, chat_jid), others
            )
        except OSError as e:
            log.warning("channel memory: load_for_prompt failed for %s: %s", chat_jid, e)
            return ""

    def _ensure_watermarks(self) -> None:
        """Create the per-group watermark row the first time we see a group so
        we don't backfill its whole history. A small lookback lets a message
        sent moments before the group resolved still get handled."""
        for jid, name in self._groups.items():
            if jid in self._initialized:
                continue
            existing = self.db.get_wa_session(jid)
            if existing is None:
                lookback = (
                    datetime.now(timezone.utc)
                    - timedelta(hours=self.cfg.whatsapp_first_run_lookback_hours)
                ).strftime("%Y-%m-%d %H:%M:%S+00:00")
                self.db.init_wa_session(jid, lookback)
                log.info(
                    "whatsapp listener: first run for %s (%s), watermark=%s "
                    "(%.1fh lookback)",
                    name, jid, lookback,
                    self.cfg.whatsapp_first_run_lookback_hours,
                )
            else:
                log.info(
                    "whatsapp listener: resuming %s (%s), watermark=%s, chat_id=%s",
                    name, jid, existing["last_seen_ts"], existing["chat_id"],
                )
            self._initialized.add(jid)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _handle_after_previous(
        self,
        previous: asyncio.Task[None] | None,
        chat_jid: str,
        msg_id: str,
        user_text: str,
        *,
        source: str,
        media_type: str | None,
        media_filename: str | None,
        media_msg_id: str | None = None,
        sender: str = "",
        from_me: bool = False,
    ) -> None:
        """Run `_handle_message` after any earlier chained handler for this chat.

        Ensures FIFO ordering across poll batches (voice note before the text
        sent the same second, etc.).
        """
        if previous is not None:
            try:
                await previous
            except Exception:
                log.warning(
                    "prior whatsapp handler failed (continuing chain) chat=%s",
                    chat_jid,
                    exc_info=True,
                )
        await self._handle_message(
            chat_jid,
            msg_id,
            user_text,
            source=source,
            media_type=media_type,
            media_filename=media_filename,
            media_msg_id=media_msg_id,
            sender=sender,
            from_me=from_me,
        )

    # --- bridge db reads ---

    def _bridge_conn(self) -> sqlite3.Connection:
        # Read-only — the bridge writes here, we only consume. WAL mode means
        # concurrent reads while it writes are safe.
        conn = sqlite3.connect(
            f"file:{self.cfg.whatsapp_messages_db}?mode=ro",
            uri=True,
            timeout=5.0,
        )
        conn.row_factory = sqlite3.Row
        return conn

    def _fetch_new_messages(
        self, chat_jid: str, after_ts: str
    ) -> list[sqlite3.Row]:
        """Return messages strictly newer than after_ts, oldest-first.

        Includes media rows (which have empty content but media_type set) so
        the listener can auto-trigger on them: voice notes get transcribed,
        documents/images/videos get auto-downloaded and handed to the agent
        as a "file follow-up" without requiring the trigger word. The bridge
        stores quoted_message_id when WhatsApp's reply-to feature is used.

        Also includes the filename column so the prompt can show the agent
        the original file name when handing off non-audio media — useful
        because some clients (mostly iOS) replace the user-visible name with
        a UUID at upload time, and the agent shouldn't have to guess.
        """
        with self._bridge_conn() as conn:
            return list(conn.execute(
                """SELECT id, chat_jid, sender, content, timestamp, is_from_me,
                          media_type, filename, quoted_message_id
                   FROM messages
                   WHERE chat_jid = ?
                     AND timestamp > ?
                     AND (
                       (content IS NOT NULL AND content != '')
                       OR media_type IN ('audio','document','image','video')
                     )
                   ORDER BY timestamp ASC""",
                (chat_jid, after_ts),
            ).fetchall())

    def _quoted_is_bot_reply(self, chat_jid: str, quoted_id: str) -> bool:
        """True iff the quoted message exists in the bridge DB and looks like
        one of our own previous replies. We tag every outgoing reply with
        BOT_REPLY_TAG, so 'is_from_me=1 AND content starts with the tag' is a
        bulletproof discriminator vs. messages User sent to himself."""
        if not quoted_id:
            return False
        with self._bridge_conn() as conn:
            row = conn.execute(
                """SELECT content, is_from_me FROM messages
                   WHERE id = ? AND chat_jid = ? LIMIT 1""",
                (quoted_id, chat_jid),
            ).fetchone()
        if row is None:
            return False
        if not bool(row["is_from_me"]):
            return False
        content = (row["content"] or "").lstrip()
        return content.startswith(BOT_REPLY_TAG)

    def _outgoing_ids_since(self, chat_jid: str, since_ts: str) -> list[str]:
        """IDs of the BOT's own outgoing messages since `since_ts`, used to
        pre-dedup our sends before the next poll sees them.

        CRITICAL: we filter to messages tagged with BOT_REPLY_TAG. On this
        bridge the user's OWN messages are also `is_from_me=1`, so marking every
        is_from_me row (as we used to) silently swallowed any message User sent
        while an earlier turn was still running — the post-send sweep would mark
        it processed before it was ever handled. Only the ack + first reply
        chunk carry the tag; untagged later chunks don't re-trigger anyway (no
        trigger word), so scoping to the tag is both safe and correct."""
        with self._bridge_conn() as conn:
            rows = conn.execute(
                """SELECT id, content FROM messages
                   WHERE chat_jid = ? AND is_from_me = 1 AND timestamp >= ?
                   ORDER BY timestamp ASC""",
                (chat_jid, since_ts),
            ).fetchall()
            return [
                r["id"] for r in rows
                if (r["content"] or "").lstrip().startswith(BOT_REPLY_TAG)
            ]

    # --- bridge http writes ---

    async def _download_media(
        self, msg_id: str, chat_jid: str
    ) -> Path | None:
        """Ask the bridge to download the media for `msg_id` and return the
        decrypted file path. Returns None on any failure (logs detail)."""
        try:
            resp = await self._http.post(
                "/download",
                json={"message_id": msg_id, "chat_jid": chat_jid},
                timeout=httpx.Timeout(60.0, connect=5.0),
            )
        except httpx.HTTPError as e:
            log.error("bridge /download transport error: %s", e)
            return None
        if resp.status_code >= 400:
            log.error(
                "bridge /download rejected: status=%d body=%r",
                resp.status_code, resp.text[:200],
            )
            return None
        try:
            data = resp.json()
        except Exception:
            data = {}
        if not data.get("success"):
            log.error("bridge /download returned failure: %r", data)
            return None
        path = data.get("path")
        if not path:
            log.error("bridge /download missing path: %r", data)
            return None
        p = Path(path)
        if not p.exists():
            log.error("bridge /download reported %s but file missing", p)
            return None
        return p

    def _recent_audio_ids(
        self, chat_jid: str, *, limit: int = 5, minutes: int = 45
    ) -> list[str]:
        """Audio message ids in this chat from the last `minutes`, oldest first."""
        if not self.cfg.whatsapp_messages_db.exists():
            return []
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        try:
            with self._bridge_conn() as conn:
                rows = conn.execute(
                    """SELECT id, timestamp FROM messages
                       WHERE chat_jid = ? AND media_type = 'audio'
                       ORDER BY timestamp DESC
                       LIMIT 20""",
                    (chat_jid,),
                ).fetchall()
        except sqlite3.Error as e:
            log.warning("recent audio query failed: %s", e)
            return []
        picked: list[tuple[str, str]] = []
        for row in rows:
            raw = str(row["timestamp"] or "")
            try:
                ts = datetime.fromisoformat(raw)
            except ValueError:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts < cutoff:
                continue
            picked.append((raw, str(row["id"])))
        picked.sort()
        return [msg_id for _, msg_id in picked[-limit:]]

    async def _transcribe_recent_audio(self, chat_jid: str) -> list[str]:
        texts: list[str] = []
        for msg_id in self._recent_audio_ids(chat_jid):
            path = await self._download_media(msg_id, chat_jid)
            if path is None:
                continue
            text = await self._transcribe_audio(path)
            if text:
                texts.append(text.strip())
        return texts

    async def _transcribe_audio_gemini(self, audio_path: Path) -> str | None:
        """Transcribe audio via Gemini Flash (fast, accurate Hebrew+English, handles long notes)."""
        api_key = (
            os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("ANTIGRAVITY_API_KEY", "").strip()
        )
        if not api_key:
            return None
        model = os.environ.get("TRANSCRIBE_GEMINI_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
        mime_map = {
            ".ogg": "audio/ogg",
            ".opus": "audio/ogg",
            ".oga": "audio/ogg",
            ".mp3": "audio/mpeg",
            ".m4a": "audio/mp4",
            ".mp4": "audio/mp4",
            ".wav": "audio/wav",
            ".webm": "audio/webm",
        }
        mime_type = mime_map.get(audio_path.suffix.lower(), "audio/ogg")

        def _call() -> tuple[str, dict[str, int]]:
            from google import genai
            from google.genai import types as gtypes

            client = genai.Client(vertexai=False, api_key=api_key)
            size = audio_path.stat().st_size
            uploaded = None
            try:
                if size > 15 * 1024 * 1024:
                    uploaded = client.files.upload(file=str(audio_path))
                    audio_part: Any = uploaded
                else:
                    audio_part = gtypes.Part.from_bytes(
                        data=audio_path.read_bytes(), mime_type=mime_type
                    )
                cfg_kwargs: dict[str, Any] = {"temperature": 0.0}
                try:
                    cfg_kwargs["thinking_config"] = gtypes.ThinkingConfig(
                        thinking_level="MINIMAL"
                    )
                except Exception:
                    pass
                res = client.models.generate_content(
                    model=model,
                    contents=[
                        "Transcribe this voice message accurately, verbatim, in its original language "
                        "(usually Hebrew, sometimes mixed with English technical terms). "
                        "Preserve all details, add clean punctuation and paragraphs, and output ONLY the transcript.",
                        audio_part,
                    ],
                    config=gtypes.GenerateContentConfig(**cfg_kwargs),
                )
                um = getattr(res, "usage_metadata", None)
                usage = {
                    "prompt_tokens": int(getattr(um, "prompt_token_count", None) or 0),
                    "cached_tokens": int(getattr(um, "cached_content_token_count", None) or 0),
                    "output_tokens": int(getattr(um, "candidates_token_count", None) or 0),
                    "thought_tokens": int(getattr(um, "thoughts_token_count", None) or 0),
                }
                return (res.text or "").strip(), usage
            finally:
                if uploaded is not None:
                    try:
                        client.files.delete(name=uploaded.name)
                    except Exception:
                        pass

        try:
            text, usage = await asyncio.wait_for(
                asyncio.to_thread(_call), timeout=180
            )
        except Exception as e:
            log.warning("gemini transcribe failed for %s (%s); will fall back to whisper", audio_path, e)
            return None

        if not text:
            log.warning("gemini transcribe produced empty text for %s", audio_path)
            return None

        try:
            from bot.cost_tracker import append_cost_event, compute_cost_usd

            cost_usd = compute_cost_usd(
                model,
                prompt_tokens=usage["prompt_tokens"],
                cached_tokens=usage["cached_tokens"],
                output_tokens=usage["output_tokens"],
                thought_tokens=usage["thought_tokens"],
            )
            append_cost_event(self.cfg.data_dir, {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "source": "transcribe",
                "label": audio_path.name,
                "model": f"{model}:minimal",
                "prompt_tokens": usage["prompt_tokens"],
                "cached_tokens": usage["cached_tokens"],
                "output_tokens": usage["output_tokens"],
                "thought_tokens": usage["thought_tokens"],
                "in_tokens": usage["prompt_tokens"] or None,
                "out_tokens": (usage["output_tokens"] + usage["thought_tokens"]) or None,
                "cost_usd": cost_usd,
                "status": "ok",
            })
            log.info(
                "gemini transcribe ok: file=%s chars=%d tokens=in:%d/out:%d cost=$%.4f",
                audio_path.name, len(text), usage["prompt_tokens"],
                usage["output_tokens"] + usage["thought_tokens"], cost_usd,
            )
        except Exception:
            log.debug("failed logging transcribe cost", exc_info=True)
        return text

    async def _transcribe_audio(self, audio_path: Path) -> str | None:
        """Transcribe a voice note: Gemini Flash by default, local Whisper fallback."""
        use_gemini = os.environ.get("TRANSCRIBE_BACKEND", "gemini").strip().lower() != "whisper"
        if use_gemini:
            text = await self._transcribe_audio_gemini(audio_path)
            if text:
                return text

        py = self.cfg.transcribe_python
        script = self.cfg.transcribe_script
        if not py.exists() or not script.exists():
            log.error(
                "transcribe runner missing — cannot transcribe voice notes. "
                "python=%s (exists=%s) script=%s (exists=%s). Set UA_TRANSCRIBE_PYTHON "
                "/ UA_TRANSCRIBE_SCRIPT in the env file, or provision the "
                ".venv-whisper venv. Run `python -m bot.whatsapp_only --selfcheck`.",
                py, py.exists(), script, script.exists(),
            )
            return None
        try:
            proc = await asyncio.create_subprocess_exec(
                str(py),
                str(script),
                str(audio_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            log.exception("transcribe subprocess spawn failed: %s", e)
            return None
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=TRANSCRIBE_TIMEOUT_SEC
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            log.error("transcribe timeout after %ds for %s",
                      TRANSCRIBE_TIMEOUT_SEC, audio_path)
            return None
        if proc.returncode != 0:
            log.error(
                "transcribe exit=%s for %s; stderr=%r",
                proc.returncode, audio_path, stderr.decode("utf-8", "replace")[:500],
            )
            return None
        text = stdout.decode("utf-8", "replace").strip()
        if not text:
            log.warning("transcribe produced empty text for %s", audio_path)
            return None
        return text

    async def _send_message(self, recipient: str, body: str) -> str | None:
        """Send a WhatsApp message via the bridge.

        Returns the message_id string if accepted by the bridge, or None on failure.
        Falls back to a one-shot client if `self._http` was already closed during
        shutdown so error notifications never get silently dropped.
        """
        payload = {"recipient": recipient, "message": body}
        try:
            if getattr(self._http, "is_closed", False):
                async with httpx.AsyncClient(
                    base_url=self.cfg.whatsapp_bridge_url,
                    timeout=httpx.Timeout(10.0, connect=5.0),
                ) as tmp_http:
                    resp = await tmp_http.post("/send", json=payload)
            else:
                resp = await self._http.post("/send", json=payload)
        except (httpx.HTTPError, RuntimeError) as e:
            log.error("bridge /send transport error: %s", e)
            return None
        if resp.status_code >= 400:
            log.error(
                "bridge /send rejected: status=%d body=%r",
                resp.status_code, resp.text[:200],
            )
            return None
        try:
            data = resp.json()
        except Exception:
            data = {}
        if not data.get("success", True):
            log.error("bridge /send returned failure: %r", data)
            return None
        return str(data.get("message_id") or "") or "ok"

    async def _edit_message(self, recipient: str, message_id: str, new_text: str) -> bool:
        """Edit a previously sent message via the bridge /api/edit endpoint."""
        if not message_id or message_id == "ok":
            return False
        try:
            resp = await self._http.post(
                "/edit",
                json={"recipient": recipient, "message_id": message_id, "message": new_text},
            )
        except httpx.HTTPError as e:
            log.debug("bridge /edit transport error: %s", e)
            return False
        if resp.status_code >= 400:
            log.debug(
                "bridge /edit rejected: status=%d body=%r",
                resp.status_code, resp.text[:200],
            )
            return False
        try:
            data = resp.json()
        except Exception:
            data = {}
        return bool(data.get("success", True))

    # --- main loop ---

    async def run(self, stop_event: asyncio.Event) -> None:
        """Poll every configured group forever until stop_event is set.

        Groups are (re)resolved each cycle, so a group configured by name that
        the bridge can't map yet (fresh rename / not-yet-synced new group)
        starts being polled automatically once its metadata arrives — no
        restart needed. Safe to call from gather."""
        if not self._configured:
            log.info("whatsapp listener disabled (no WHATSAPP_GROUPS configured)")
            await stop_event.wait()
            return

        if not self.cfg.whatsapp_messages_db.exists():
            log.warning(
                "whatsapp messages.db not found at %s — listener idle until it appears",
                self.cfg.whatsapp_messages_db,
            )

        self._resolve_groups()
        self._ensure_watermarks()
        try:
            reap_orphan_mcp_servers()
        except Exception:  # noqa: BLE001
            log.exception("orphan mcp reap at startup failed")

        log.info(
            "whatsapp listener loop starting (%d group(s) resolved, poll=%.1fs, "
            "trigger=%r, ttl=%.1fh, owner_only=%s, listen_all=%s)",
            len(self._groups),
            self.cfg.whatsapp_poll_interval_sec,
            self.cfg.whatsapp_trigger,
            self.cfg.whatsapp_session_ttl_hours,
            self.cfg.whatsapp_owner_only,
            self.cfg.whatsapp_listen_all,
        )

        try:
            while not stop_event.is_set():
                try:
                    # Re-resolve pending names + init watermarks for any group
                    # that became resolvable since the last cycle.
                    if self._pending_names:
                        self._resolve_groups()
                        self._ensure_watermarks()
                    for chat_jid in list(self._groups):
                        await self._poll_once(chat_jid)
                    await self._poll_discover()
                except Exception:  # noqa: BLE001 — never let one bad poll kill the loop
                    log.exception("whatsapp poll raised; continuing")
                try:
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=self.cfg.whatsapp_poll_interval_sec,
                    )
                except asyncio.TimeoutError:
                    continue
        finally:
            # Keep self._http open until in-flight handlers finish draining
            # (up to 25s) so replies and error notices aren't dropped on restart.
            for _ in range(50):
                if active_run_count() == 0:
                    break
                await asyncio.sleep(0.5)
            await self.aclose()
            log.info("whatsapp listener stopped")

    def _ensure_adhoc_chat(self, chat_jid: str) -> None:
        """Register channel memory for a listen-all chat (not WHATSAPP_GROUPS).

        Does not add the jid to `_groups`, so ad-hoc chats stay trigger-only
        and never get auto voice/media polling. Idempotent.
        """
        if chat_jid not in self._adhoc_names and chat_jid not in self._groups:
            name = self._chat_name(chat_jid) or chat_jid
            self._adhoc_names[chat_jid] = name
            if self._register_channel(chat_jid, name, chat_jid):
                self._write_channel_index()
            log.info(
                "whatsapp listen-all: registered ad-hoc chat %s (%s)", name, chat_jid
            )
        if chat_jid not in self._initialized:
            existing = self.db.get_wa_session(chat_jid)
            if existing is None:
                # Start at "now". The discover row that led here is handled
                # directly; we don't want a lookback flood of old messages.
                now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
                self.db.init_wa_session(chat_jid, now)
            self._initialized.add(chat_jid)

    def _fetch_owner_triggers_any_chat(self, after_ts: str) -> list[sqlite3.Row]:
        """the user's own messages containing the trigger, across every chat.

        Excludes chats already in WHATSAPP_GROUPS (handled by `_poll_once`)
        and excluded JIDs.
        """
        trigger = self.cfg.whatsapp_trigger
        if not trigger:
            return []
        pattern = f"%{trigger}%"
        try:
            with self._bridge_conn() as conn:
                rows = conn.execute(
                    """SELECT id, chat_jid, sender, content, timestamp, is_from_me,
                              media_type, filename, quoted_message_id
                       FROM messages
                       WHERE timestamp > ?
                         AND is_from_me = 1
                         AND content LIKE ?
                       ORDER BY timestamp ASC
                       LIMIT 100""",
                    (after_ts, pattern),
                ).fetchall()
        except sqlite3.Error as e:
            log.warning("whatsapp listen-all discover query failed: %s", e)
            return []
        out: list[sqlite3.Row] = []
        for row in rows:
            jid = (row["chat_jid"] or "").strip()
            if not jid or jid in self._groups:
                continue
            if jid in self.cfg.whatsapp_exclude_groups:
                continue
            content = (row["content"] or "").strip()
            if content.startswith(BOT_REPLY_TAG):
                continue
            out.append(row)
        return out

    async def _poll_discover(self) -> None:
        """Scan non-configured chats for User typing the trigger word."""
        if not self.cfg.whatsapp_listen_all:
            return
        if not self.cfg.whatsapp_messages_db.exists():
            return
        session = self.db.get_wa_session(DISCOVER_SESSION_JID)
        if session is None:
            lookback = (
                datetime.now(timezone.utc)
                - timedelta(hours=self.cfg.whatsapp_first_run_lookback_hours)
            ).strftime("%Y-%m-%d %H:%M:%S+00:00")
            self.db.init_wa_session(DISCOVER_SESSION_JID, lookback)
            session = self.db.get_wa_session(DISCOVER_SESSION_JID)
            log.info(
                "whatsapp listen-all: discover watermark init=%s (%.1fh lookback)",
                lookback,
                self.cfg.whatsapp_first_run_lookback_hours,
            )
        if session is None:
            return
        watermark = session["last_seen_ts"]
        rows = self._fetch_owner_triggers_any_chat(watermark)
        if not rows:
            return
        log.info("whatsapp listen-all: %d candidate(s)", len(rows))
        for row in rows:
            ts = row["timestamp"]
            self.db.bump_wa_last_seen(DISCOVER_SESSION_JID, ts)
            chat_jid = (row["chat_jid"] or "").strip()
            msg_id = row["id"]
            if self.db.is_wa_processed(msg_id):
                continue
            content = (row["content"] or "").strip()
            payload = _extract_trigger_payload(content, self.cfg.whatsapp_trigger)
            if not payload:
                self.db.mark_wa_processed(msg_id, chat_jid)
                continue
            self._ensure_adhoc_chat(chat_jid)
            sender = row["sender"]
            media_type = (row["media_type"] or "").strip()
            filename = (row["filename"] or "").strip() if "filename" in row.keys() else ""
            log.info(
                "whatsapp trigger msg=%s from=%s is_from_me=%s source=%s text=%r"
                " media_type=%s filename=%r",
                msg_id, sender, True, "text",
                payload[:120],
                media_type or "-", filename or "-",
            )
            self.db.mark_wa_processed(msg_id, chat_jid)
            prev = self._wa_chain_tail.get(chat_jid)
            t = asyncio.create_task(
                self._handle_after_previous(
                    prev,
                    chat_jid,
                    msg_id,
                    payload,
                    source="text",
                    media_type=media_type or None,
                    media_filename=filename or None,
                    sender=sender,
                    from_me=True,
                ),
                name=f"wa-{msg_id[:12]}",
            )
            self._wa_chain_tail[chat_jid] = t

    async def _poll_once(self, chat_jid: str) -> None:
        if not self.cfg.whatsapp_messages_db.exists():
            return
        session = self.db.get_wa_session(chat_jid)
        if session is None:
            return  # initialized at boot — should never happen here, but be safe
        watermark = session["last_seen_ts"]
        try:
            rows = self._fetch_new_messages(chat_jid, watermark)
        except sqlite3.Error as e:
            log.warning("whatsapp messages.db read failed: %s", e)
            return
        if not rows:
            return

        log.debug("whatsapp poll: %d new row(s) in %s", len(rows), chat_jid)
        for row in rows:
            msg_id = row["id"]
            ts = row["timestamp"]
            content = (row["content"] or "").strip()
            sender = row["sender"]
            is_from_me = bool(row["is_from_me"])
            media_type = (row["media_type"] or "").strip()
            # quoted_message_id may be NULL in pre-migration rows.
            quoted_id = (row["quoted_message_id"] or "").strip() if "quoted_message_id" in row.keys() else ""

            # Always advance the watermark first. Even if we skip this message
            # for any reason below, we don't want to keep re-evaluating it.
            self.db.bump_wa_last_seen(chat_jid, ts)

            if self.db.is_wa_processed(msg_id):
                continue

            if content.startswith(BOT_REPLY_TAG):
                self.db.mark_wa_processed(msg_id, chat_jid)
                continue
            if _owner_gate_blocks(self.cfg, chat_jid, is_from_me):
                self.db.mark_wa_processed(msg_id, chat_jid)
                continue

            # Decide trigger source in priority order:
            #   1. Voice/audio messages → auto-trigger (transcribe later in the
            #      handler so we don't block the polling loop), EXCEPT in
            #      NO_VOICE_AUTO_CHANNEL_KEYS (e.g. קבוצה-משפחתית): those need a wake
            #      word in the caption or a reply-to-bot, like images.
            #   2. WhatsApp reply-to-bot → auto-trigger with raw text. If the
            #      reply itself is a media file (e.g. user replies to bot with
            #      a PDF), treat it as media too — the file IS the answer.
            #   3. Text containing the configured trigger word anywhere →
            #      strip the trigger (and surrounding separators) and trigger.
            #   4. Document/video sent without a caption → auto-trigger as
            #      "media" follow-up. Images are NOT auto-triggered —
            #      family/chat groups share photos constantly, so an image only
            #      wakes the bot when the caption has the trigger word, or when
            #      it's a reply to a bot message.
            # Anything else is a "regular" message in the group (e.g. User
            # writing a note to himself, or a casual photo) — mark processed
            # and skip.
            source: str | None = None
            user_text: str = ""

            if media_type == "audio":
                # Skip our own outgoing audio if/when the bot ever sends voice.
                # Today the bot only sends text, so this branch is defensive.
                channel_key = self._keys.get(chat_jid)
                is_reply_to_bot = bool(
                    quoted_id and self._quoted_is_bot_reply(chat_jid, quoted_id)
                )
                caption_has_trigger = bool(
                    content
                    and _extract_trigger_payload(content, self.cfg.whatsapp_trigger)
                    is not None
                )
                if (
                    _voice_auto_allowed(channel_key)
                    or is_reply_to_bot
                    or caption_has_trigger
                ):
                    source = "voice"
                    user_text = ""  # filled in by the handler after transcription
                else:
                    self.db.mark_wa_processed(msg_id, chat_jid)
                    log.info(
                        "whatsapp: skipping voice auto-trigger in %s msg=%s",
                        self._labels.get(chat_jid) or channel_key or chat_jid,
                        msg_id,
                    )
                    continue
            elif quoted_id and self._quoted_is_bot_reply(chat_jid, quoted_id):
                if media_type in ("document", "image", "video") and _is_uncaptioned_media_placeholder_body(
                    content
                ):
                    # Reply-to-bot with a file but no real caption — treat as media.
                    source = "media"
                elif not content:
                    # Empty reply (sticker, reaction-style empty body) — skip.
                    self.db.mark_wa_processed(msg_id, chat_jid)
                    continue
                else:
                    source = "reply"
                    user_text = content
            elif (
                media_type in ("document", "video")
                and _is_uncaptioned_media_placeholder_body(content)
            ):
                # Uncaptioned non-audio media — treat as "file follow-up".
                # Images intentionally excluded (see priority list above).
                source = "media"
            else:
                payload = _extract_trigger_payload(
                    content, self.cfg.whatsapp_trigger
                )
                if payload is None:
                    # No trigger word anywhere — mark processed so we don't
                    # re-evaluate if the watermark ever rewinds during dev
                    # / DB resets. Covers casual photos with no caption.
                    self.db.mark_wa_processed(msg_id, chat_jid)
                    continue
                if not payload:
                    self.db.mark_wa_processed(msg_id, chat_jid)
                    log.info(
                        "whatsapp: empty trigger payload from %s, skipping",
                        sender,
                    )
                    continue
                if media_type in ("document", "image", "video"):
                    # Caption addressed the bot + attached file -> hand both.
                    source = "media"
                    user_text = payload
                else:
                    source = "text"
                    user_text = payload

            # If the user quoted a media message (e.g. replied to an image with
            # "עוזרי מה יש בתמונה?"), inherit the media from the quoted message.
            download_msg_id = msg_id
            if source == "text" and quoted_id:
                try:
                    with self._bridge_conn() as conn:
                        q_row = conn.execute(
                            "SELECT media_type, filename FROM messages WHERE id=? AND chat_jid=? LIMIT 1",
                            (quoted_id, chat_jid),
                        ).fetchone()
                        if q_row and (q_row["media_type"] or "").strip() in (
                            "document", "image", "video"
                        ):
                            media_type = (q_row["media_type"] or "").strip()
                            filename = (q_row["filename"] or "").strip()
                            download_msg_id = quoted_id
                            source = "media"
                except sqlite3.Error:
                    pass

            # Original filename for non-audio media; harmless to grab
            # unconditionally because the column is just an empty string for
            # text rows.
            filename = (row["filename"] or "").strip() if "filename" in row.keys() else ""

            if source == "text" and not media_type:
                follow = _following_image(rows, row, sender)
                if follow is not None:
                    source = "media"
                    media_type = "image"
                    filename = (follow["filename"] or "").strip() if "filename" in follow.keys() else ""
                    download_msg_id = follow["id"]
                    self.db.mark_wa_processed(follow["id"], chat_jid)

            log.info(
                "whatsapp trigger msg=%s from=%s is_from_me=%s source=%s text=%r"
                " media_type=%s filename=%r",
                msg_id, sender, is_from_me, source,
                (user_text or f"<{media_type}>")[:120],
                media_type or "-", filename or "-",
            )
            self.db.mark_wa_processed(msg_id, chat_jid)
            prev = self._wa_chain_tail.get(chat_jid)
            t = asyncio.create_task(
                self._handle_after_previous(
                    prev,
                    chat_jid,
                    msg_id,
                    user_text,
                    source=source,
                    media_type=media_type or None,
                    media_filename=filename or None,
                    media_msg_id=download_msg_id if download_msg_id != msg_id else None,
                    sender=sender,
                    from_me=is_from_me,
                ),
                name=f"wa-{msg_id[:12]}",
            )
            self._wa_chain_tail[chat_jid] = t

    async def _handle_message(
        self,
        chat_jid: str,
        msg_id: str,
        user_text: str,
        *,
        source: str = "text",
        media_type: str | None = None,
        media_filename: str | None = None,
        media_msg_id: str | None = None,
        sender: str = "",
        from_me: bool = False,
    ) -> None:
        """Run the agent for one trigger message and ship the reply.

        Held under a per-chat lock so two rapid-fire triggers in the same
        group never run cursor-agent --resume concurrently (which corrupts
        the chat). For voice and media messages, the lock is acquired BEFORE
        the bridge download / transcription subprocess too — concurrent
        downloads also fight for the same bridge port.

        A robot reaction goes on the user's message before the lock, so they
        see it immediately. The answer is the only message the bot sends.
        """
        send_started = _now_utc_str()
        await self._react(chat_jid, msg_id, sender, from_me)
        media_path: Path | None = None
        async with self._lock(chat_jid):
            progress = WhatsAppProgressTracker(self, chat_jid, None)
            progress.start()
            # "עוזרי תתמלל" means the voice notes already in this chat, not a
            # new recording. Pull the last few and put the text in the prompt.
            if source == "text" and wants_recent_transcripts(user_text):
                progress.set_step("מתמלל הקלטות...")
                transcripts = await self._transcribe_recent_audio(chat_jid)
                if transcripts:
                    joined = "\n---\n".join(transcripts)
                    user_text = (
                        "תמלול ההודעות הקוליות האחרונות בצ'אט הזה:\n"
                        f"{joined}\n\n"
                        f"{user_text}"
                    )

            # Voice path: download then transcribe before running the agent.
            if source == "voice":
                progress.set_step("מוריד הקלטה...")
                audio_path = await self._download_media(msg_id, chat_jid)
                if audio_path is None:
                    progress.stop()
                    await self._send_safe(
                        chat_jid,
                        "⚠️ לא הצלחתי להוריד את הודעה הקולית מהגשר של ווטסאפ.",
                    )
                    return
                log.info("whatsapp voice: transcribing %s", audio_path)
                progress.set_step("מתמלל הקלטה...")
                transcript = await self._transcribe_audio(audio_path)
                if not transcript:
                    progress.stop()
                    await self._send_safe(
                        chat_jid,
                        "⚠️ לא הצלחתי לתמלל את ההקלטה (ייתכן שתיים, רעש, או"
                        " טעות במודל). אפשר לנסות שוב או להקליד.",
                    )
                    return
                user_text = transcript
                log.info(
                    "whatsapp voice transcript msg=%s len=%d preview=%r",
                    msg_id, len(transcript), transcript[:120],
                )

            # Media path: download the file so the agent has a local path to
            # Read. Failures are non-fatal — we still run the agent so it can
            # politely tell the user the download failed (the prompt has a
            # branch for that).
            if source == "media":
                progress.set_step("מוריד קובץ...")
                target_media_id = media_msg_id or msg_id
                media_path = await self._download_media(target_media_id, chat_jid)
                if media_path is None:
                    log.warning(
                        "whatsapp media: download failed for msg=%s target=%s type=%s name=%r",
                        msg_id, target_media_id, media_type, media_filename,
                    )
                else:
                    log.info(
                        "whatsapp media: downloaded msg=%s target=%s type=%s name=%r path=%s",
                        msg_id, target_media_id, media_type, media_filename, media_path,
                    )

            session = self.db.get_wa_session(chat_jid)
            chat_id = session["chat_id"] if session else None
            session_started_at = session["session_started_at"] if session else None

            fresh_session = False
            if chat_id and _is_session_stale(
                session_started_at, self.cfg.whatsapp_session_ttl_hours
            ):
                log.info(
                    "whatsapp: session for %s expired (started %s), starting fresh",
                    chat_jid, session_started_at,
                )
                self.db.clear_wa_chat_id(chat_jid)
                chat_id = None
            if chat_id:
                heavy = resume_is_heavy(chat_id, data_dir=self.cfg.data_dir)
                if heavy:
                    log.info(
                        "whatsapp: dropping heavy session %s for %s (%s),"
                        " next turn uses channel memory",
                        chat_id, chat_jid, heavy,
                    )
                    self.db.clear_wa_chat_id(chat_jid)
                    chat_id = None
            if chat_id is None:
                fresh_session = True

            prior_context = ""
            # Bootstrap recent group history for either a fresh session or a
            # media trigger. Media specifically NEEDS the prior text context
            # because there's no user message body to anchor on — the agent
            # is reasoning about "why was this file just sent?" purely from
            # the conversation around it.
            if fresh_session or source == "media":
                prior_context = _recent_chat_history(
                    self.cfg.whatsapp_messages_db,
                    chat_jid,
                    self.cfg.whatsapp_session_bootstrap_hours,
                    exclude_msg_id=msg_id,
                    sender_names=self.cfg.whatsapp_sender_names,
                    max_chars=self.cfg.whatsapp_session_bootstrap_max_chars,
                )
                if prior_context:
                    log.info(
                        "whatsapp: bootstrapping fresh session for %s with %d"
                        " chars / %d lines of recent history",
                        chat_jid,
                        len(prior_context),
                        prior_context.count("\n") + 1,
                    )

            if _is_bot_status_check(user_text):
                progress.stop()
                status_reply = _format_bot_status(self.cfg, self.db)
                await self._send_safe(chat_jid, status_reply)
                return

            from .tool_policy import tool_policy_for_chat

            tasks_policy = tool_policy_for_chat(
                chat_jid, self.cfg.whatsapp_tasks_only_groups
            )
            if tasks_policy is None and _is_funds_check(
                chat_jid, self._groups.get(chat_jid) or "", user_text
            ):
                progress.set_step("מושך מיטב ומסלקה...")
                try:
                    await self._reply_funds_status(chat_jid)
                finally:
                    progress.stop()
                return

            prompt = _build_prompt(
                user_text,
                fresh_session=fresh_session,
                source=source,
                prior_context=prior_context,
                media_path=str(media_path) if media_path else None,
                media_type=media_type,
                media_filename=media_filename,
                group_name=(
                    self._groups.get(chat_jid)
                    or getattr(self, "_adhoc_names", {}).get(chat_jid)
                    or chat_jid
                ),
                group_jid=chat_jid,
                rules_block=self._rules_block(chat_jid),
                tasks_only=tasks_policy is not None,
            )

            # Pick fast vs deep tier per request. The router strips the
            # listener's preamble + bootstrap transcript before classifying,
            # so it's looking at just the user's actual text.
            routed = resolve_model(
                prompt,
                fast_model=self.cfg.gemini_model_fast,
                deep_model=self.cfg.gemini_model,
            )
            async def _slow_run_notifier() -> None:
                try:
                    await asyncio.sleep(SLOW_RUN_NOTICE_SEC)
                    await self._send_safe(
                        chat_jid,
                        "⏳ עדיין עובד על זה, זה לוקח קצת יותר זמן מהרגיל...",
                    )
                except asyncio.CancelledError:
                    return
                except Exception:  # noqa: BLE001
                    log.debug("slow-run notice failed", exc_info=True)

            slow_notice_task = asyncio.create_task(
                _slow_run_notifier(), name=f"wa-slow-{msg_id[:12]}"
            )
            try:
                progress.set_step("מתחיל לעבוד...")
                try:
                    result = await run_agent(
                        prompt,
                        chat_id=chat_id,
                        model=routed.model,
                        workspace=self.cfg.workspace,
                        timeout=AGENT_TIMEOUT_SEC,
                        on_event=progress.handle_event,
                        tool_policy=tasks_policy,
                    )
                except AgentRunError as resume_err:
                    err_low = str(resume_err).lower()
                    if chat_id and any(
                        tok in err_low
                        for tok in ("max token limit", "hitting truncation", "checkpoint")
                    ):
                        log.warning(
                            "whatsapp run for %s hit context/checkpoint limit on resumed"
                            " session %s — clearing session and retrying fresh",
                            msg_id, chat_id,
                        )
                        self.db.clear_wa_chat_id(chat_jid)
                        chat_id = None
                        fresh_session = True
                        fresh_prior = _recent_chat_history(
                            self.cfg.whatsapp_messages_db,
                            chat_jid,
                            self.cfg.whatsapp_session_bootstrap_hours,
                            exclude_msg_id=msg_id,
                            sender_names=self.cfg.whatsapp_sender_names,
                            max_chars=self.cfg.whatsapp_session_bootstrap_max_chars,
                        )
                        fresh_prompt = _build_prompt(
                            user_text,
                            fresh_session=True,
                            source=source,
                            prior_context=fresh_prior,
                            media_path=str(media_path) if media_path else None,
                            media_type=media_type,
                            media_filename=media_filename,
                            group_name=(
                                self._groups.get(chat_jid)
                                or getattr(self, "_adhoc_names", {}).get(chat_jid)
                                or chat_jid
                            ),
                            group_jid=chat_jid,
                            rules_block=self._rules_block(chat_jid),
                            tasks_only=tasks_policy is not None,
                        )
                        result = await run_agent(
                            fresh_prompt,
                            chat_id=None,
                            model=routed.model,
                            workspace=self.cfg.workspace,
                            timeout=AGENT_TIMEOUT_SEC,
                            on_event=progress.handle_event,
                            tool_policy=tasks_policy,
                        )
                    else:
                        raise
            except AgentCancelled:
                progress.stop()
                log.warning("whatsapp run for %s cancelled", msg_id)
                await self._send_safe(chat_jid, "🛑 הפעולה בוטלה.")
                return
            except AgentTimeout:
                progress.stop()
                log.error("whatsapp run for %s timed out", msg_id)
                await self._send_safe(
                    chat_jid,
                    "⏳ הפעולה לקחה יותר מדי זמן (timeout). "
                    "אם ביקשת לעדכן הזמנה או לבצע פעולה, כדאי לבדוק לפני שמנסים שוב.",
                )
                return
            except AgentRunError as e:
                progress.stop()
                log.exception("whatsapp run for %s failed: %s", msg_id, e)
                await self._send_safe(chat_jid, _format_user_error(e))
                return
            except Exception as e:  # noqa: BLE001
                progress.stop()
                log.exception("whatsapp run for %s unexpected error", msg_id)
                await self._send_safe(chat_jid, _format_user_error(e))
                return
            finally:
                slow_notice_task.cancel()
                try:
                    await slow_notice_task
                except asyncio.CancelledError:
                    pass
                progress.stop()

            # Persist the chat_id only on success — saves us from caching a
            # broken half-initialized session.
            if fresh_session and result.chat_id:
                self.db.set_wa_chat_id(chat_jid, result.chat_id, _now_utc_str())
                log.info(
                    "whatsapp: minted new session chat_id=%s for %s",
                    result.chat_id, chat_jid,
                )

            reply = _strip_thinking_preamble((result.text or "").strip())
            if reply and _is_noop_whatsapp_reply(reply):
                log.info(
                    "whatsapp reply for %s: noop token — nothing sent",
                    msg_id,
                )
                await progress.rewind_ack()
                return
            if not reply:
                reply = "(empty response)"
            else:
                await progress.rewind_ack()
            cost_footer = format_action_cost_footer(
                getattr(result, "cost_usd", 0.0),
                model=getattr(result, "model", "") or routed.model,
                prompt_tokens=getattr(result, "prompt_tokens", 0),
                cached_tokens=getattr(result, "cached_tokens", 0),
                output_tokens=getattr(result, "output_tokens", 0),
                thought_tokens=getattr(result, "thought_tokens", 0),
            )
            if cost_footer:
                reply = f"{reply}\n\n{cost_footer}"
            chunks = _chunk_text(reply)
            log.info(
                "whatsapp reply for %s: %d chunk(s), total %d chars",
                msg_id, len(chunks), len(reply),
            )

            # Pin a "delivery in flight" slot so a systemd restart that
            # fires after `run_agent` returned doesn't SIGTERM us in the
            # middle of the multi-chunk send loop.
            sent_any = False
            async with track_delivery():
                for i, chunk in enumerate(chunks, 1):
                    # Tag only the first chunk so User can spot bot replies in
                    # the group. Re-tagging every chunk would be visually noisy
                    # for long replies.
                    outbound = f"{BOT_REPLY_TAG} {chunk}" if i == 1 else chunk
                    msg_id_sent = await self._send_message(chat_jid, outbound)
                    sent_any = sent_any or (msg_id_sent is not None)
                    if not msg_id_sent:
                        break
                    if i < len(chunks):
                        await asyncio.sleep(CHUNK_GAP_SEC)

            # Race-proofing: as soon as we've sent something, the bridge will
            # write our outgoing messages (ack + reply chunks) into messages.db
            # with is_from_me=1. Without this sweep the next poll could
            # (theoretically) re-trigger on our own output if any of it ever
            # happened to start with the trigger word. We forbid that in the
            # prompt, but trust-but-verify.
            #
            # We use send_started (captured before the ack) so the ack is
            # covered too, not just the agent's reply.
            if sent_any:
                await asyncio.sleep(OUTGOING_FLUSH_WAIT_SEC)
                try:
                    out_ids = self._outgoing_ids_since(chat_jid, send_started)
                    for out_id in out_ids:
                        self.db.mark_wa_processed(out_id, chat_jid)
                    if out_ids:
                        log.debug(
                            "whatsapp: pre-marked %d outgoing message(s) as processed: %s",
                            len(out_ids), out_ids,
                        )
                except sqlite3.Error as e:
                    log.warning("post-send dedup lookup failed: %s", e)

            # Optional reliability backstop: a cheap fast-model pass that updates
            # the channel-memory files from this exchange, in case the main
            # agent didn't. Off unless WHATSAPP_MEMORY_REFLECTION=1. Runs after
            # the reply is sent (user already got their answer) and never breaks
            # the turn.
            if (
                self.cfg.whatsapp_memory_reflection
                and source != "media"
                and tasks_policy is None
            ):
                try:
                    await self._run_memory_reflection(chat_jid, user_text, reply)
                except Exception:  # noqa: BLE001
                    log.warning("memory reflection failed for %s", msg_id, exc_info=True)

    async def _run_memory_reflection(
        self, chat_jid: str, user_text: str, reply: str
    ) -> None:
        rules_block = self._rules_block(chat_jid)
        if not rules_block:
            return
        label = self._labels.get(chat_jid, chat_jid)
        prompt = (
            "[MEMORY REFLECTION — this is an internal maintenance pass; do NOT"
            " send any WhatsApp reply.]\n"
            f"You just handled a message in the '{label}' WhatsApp channel."
            " Review the exchange and update your channel-memory files IF (and"
            " only if) you learned something durable worth remembering across"
            " sessions. Edit the files directly with your Edit/Write tools using"
            " the routing rules below. If nothing durable, do nothing. Keep"
            " files concise — consolidate, don't append forever.\n\n"
            f"{rules_block}\n\n"
            f"User said: {user_text}\n"
            f"You replied: {reply}\n"
        )
        await run_agent(
            prompt,
            chat_id=None,
            model=self.cfg.gemini_model_fast,
            workspace=self.cfg.workspace,
            timeout=AGENT_TIMEOUT_SEC,
        )

    async def _react(
        self, chat_jid: str, message_id: str, sender: str = "", from_me: bool = False,
    ) -> bool:
        """Mark the user's message with the thinking emoji. Failures stay quiet."""
        try:
            resp = await self._http.post(
                "/react",
                json={
                    "recipient": chat_jid,
                    "message_id": message_id,
                    "sender": sender,
                    "from_me": from_me,
                    "emoji": THINKING_EMOJI,
                },
            )
        except Exception:
            log.debug("bridge /react failed", exc_info=True)
            return False
        if resp.status_code >= 400:
            log.info("bridge /react rejected: status=%s", resp.status_code)
            return False
        return True

    async def _reply_funds_status(self, chat_jid: str) -> None:
        script = self.cfg.workspace / "scripts" / "daily_finance_whatsapp.py"
        python = self.cfg.workspace / ".venv" / "bin" / "python"
        if not python.exists():
            python = Path("python3")
        proc = await asyncio.create_subprocess_exec(
            str(python),
            str(script),
            "--funds-only",
            cwd=str(self.cfg.workspace),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, _err = await asyncio.wait_for(proc.communicate(), timeout=240)
        except asyncio.TimeoutError:
            proc.kill()
            log.error("funds status timed out")
            await self._send_safe(chat_jid, "המשיכה של מיטב והמסלקה לא הסתיימה בזמן.")
            return
        text = (out or b"").decode(errors="replace").strip()
        log.info("funds status rc=%s chars=%d", proc.returncode, len(text))
        if proc.returncode != 0 or not text:
            await self._send_safe(chat_jid, "המשיכה של מיטב והמסלקה נכשלה.")
            return
        await self._send_safe(chat_jid, text)

    async def _send_safe(self, chat_jid: str, body: str) -> str | None:
        # Always tag status/error messages so they're recognizable as
        # bot output in the group.
        try:
            return await self._send_message(chat_jid, f"{BOT_REPLY_TAG} {body}")
        except Exception:  # noqa: BLE001
            log.exception("whatsapp _send_safe failed")
            return None
