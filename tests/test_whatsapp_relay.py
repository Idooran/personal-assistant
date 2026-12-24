"""Mocked tests for the $0 WhatsApp → Grok webhook relay."""
from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from aiohttp.test_utils import TestClient, TestServer

from bot.whatsapp_relay import (
    LoopGuard,
    RelayConfig,
    RelayState,
    WhatsAppRelay,
    build_webhook_payload,
    jid_allowed,
    load_relay_config,
    media_public_url,
    message_matches_trigger,
    normalize_sender_identity,
    parse_allowed_senders,
    parse_reply_payload,
    resolve_context_mode,
    sender_is_allowed,
    should_forward_message,
    tokens_equal,
    validate_relay_config,
)

GROUP_ALWAYS = "120000000000000001@g.us"
GROUP_NAMED = "120000000000000002@g.us"
GROUP_OTHER = "120000000000000099@g.us"
DM_ALLOWED = "15551234567@s.whatsapp.net"
SENDER_A_LOCAL = "0500000001"
SENDER_A_E164 = "972500000001"
SENDER_B_E164 = "972500000002"
SENDER_OTHER = "972500000099"
SENDER_LID = "12345678901234"
WEBHOOK_SECRET = "test-webhook-secret-value"
REPLY_TOKEN = "test-reply-token-value"
WEBHOOK_URL = "https://example.test/hooks/grok"


def _cfg(tmp: Path, **overrides) -> RelayConfig:
    base = dict(
        allowed_jids=frozenset({GROUP_ALWAYS, GROUP_NAMED, DM_ALLOWED}),
        always_jids=frozenset({GROUP_ALWAYS}),
        trigger_names=("Grok", "גרוק"),
        webhook_url=WEBHOOK_URL,
        webhook_secret=WEBHOOK_SECRET,
        reply_token=REPLY_TOKEN,
        reply_host="127.0.0.1",
        reply_port=0,
        poll_interval_sec=0.05,
        messages_db=tmp / "messages.db",
        bridge_url="http://127.0.0.1:8080/api",
        sender_names={"15551234567": "Alex"},
        data_dir=tmp / "data",
        first_run_lookback_hours=24.0,
        context_messages=10,
        context_mode="auto",
    )
    base.update(overrides)
    cfg = RelayConfig(**base)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def _init_bridge_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE chats (
            jid TEXT PRIMARY KEY,
            name TEXT,
            last_message_time TEXT
        );
        CREATE TABLE messages (
            id TEXT,
            chat_jid TEXT,
            sender TEXT,
            content TEXT,
            timestamp TEXT,
            is_from_me INTEGER,
            media_type TEXT,
            filename TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO chats(jid, name, last_message_time) VALUES (?, ?, ?)",
        (GROUP_ALWAYS, "Family", "2026-01-01 00:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO chats(jid, name, last_message_time) VALUES (?, ?, ?)",
        (GROUP_NAMED, "Office", "2026-01-01 00:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO chats(jid, name, last_message_time) VALUES (?, ?, ?)",
        ("15551234567@s.whatsapp.net", "Alex", "2026-01-01 00:00:00+00:00"),
    )
    conn.commit()
    conn.close()


def _insert_message(
    path: Path,
    *,
    msg_id: str,
    chat_jid: str,
    content: str,
    timestamp: str = "2026-12-24 10:00:00+00:00",
    sender: str = "15551234567@s.whatsapp.net",
    is_from_me: int = 0,
    media_type: str = "",
    filename: str = "",
) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        """INSERT INTO messages(id, chat_jid, sender, content, timestamp, is_from_me, media_type, filename)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (msg_id, chat_jid, sender, content, timestamp, is_from_me, media_type, filename),
    )
    conn.commit()
    conn.close()


VOICE_BYTES = b"OggS-fake-voice-note-bytes"


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {"success": True, "message_id": "out-1"}
        self.text = json.dumps(self._payload)

    def json(self) -> dict:
        return self._payload


class AllowlistAndRoutingTests(unittest.TestCase):
    def test_inbound_allowlist_rejects_unknown_jid(self) -> None:
        allowed = {GROUP_ALWAYS, GROUP_NAMED}
        self.assertFalse(
            should_forward_message(
                chat_jid=GROUP_OTHER,
                text="Grok hello",
                allowed_jids=allowed,
                always_jids={GROUP_ALWAYS},
                trigger_names=("Grok",),
            )
        )
        self.assertFalse(jid_allowed(GROUP_OTHER, allowed))

    def test_always_forward_group_skips_trigger(self) -> None:
        self.assertTrue(
            should_forward_message(
                chat_jid=GROUP_ALWAYS,
                text="plain family chat with no name",
                allowed_jids={GROUP_ALWAYS, GROUP_NAMED},
                always_jids={GROUP_ALWAYS},
                trigger_names=("Grok", "גרוק"),
            )
        )

    def test_named_group_requires_trigger(self) -> None:
        kwargs = dict(
            chat_jid=GROUP_NAMED,
            allowed_jids={GROUP_ALWAYS, GROUP_NAMED},
            always_jids={GROUP_ALWAYS},
            trigger_names=("Grok", "גרוק"),
        )
        self.assertFalse(should_forward_message(text="hello everyone", **kwargs))
        self.assertTrue(should_forward_message(text="Grok what's up", **kwargs))

    def test_english_trigger_case_insensitive_and_mention(self) -> None:
        names = ("Grok",)
        self.assertTrue(message_matches_trigger("grok hello", names))
        self.assertTrue(message_matches_trigger("GROK, status?", names))
        self.assertTrue(message_matches_trigger("@Grok ping", names))
        self.assertTrue(message_matches_trigger("hey @grok can you check", names))
        self.assertTrue(message_matches_trigger("please ask Grok later", names))
        self.assertFalse(message_matches_trigger("Grokbot hello", names))
        self.assertFalse(message_matches_trigger("hello everyone", names))

    def test_hebrew_trigger(self) -> None:
        names = ("גרוק",)
        self.assertTrue(message_matches_trigger("גרוק מה השעה?", names))
        self.assertTrue(message_matches_trigger("@גרוק תבדוק", names))
        self.assertTrue(message_matches_trigger("היי גרוק, מה קורה", names))
        self.assertFalse(message_matches_trigger("שלום לכולם", names))

    def test_empty_trigger_list_forwards_all_allowlisted(self) -> None:
        self.assertTrue(
            should_forward_message(
                chat_jid=GROUP_NAMED,
                text="no name needed",
                allowed_jids={GROUP_NAMED},
                always_jids=set(),
                trigger_names=(),
            )
        )

    def test_always_jids_must_be_subset_of_allowlist_at_load(self) -> None:
        env = {
            "WHATSAPP_RELAY_ALLOWED_JIDS": GROUP_NAMED,
            "WHATSAPP_RELAY_ALWAYS_JIDS": f"{GROUP_NAMED},{GROUP_OTHER}",
            "WHATSAPP_RELAY_TRIGGER_NAMES": "Grok",
            "GROK_WEBHOOK_URL": WEBHOOK_URL,
            "GROK_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "WHATSAPP_BRIDGE_REPLY_TOKEN": REPLY_TOKEN,
        }
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, env, clear=False):
            rcfg = load_relay_config()
        self.assertEqual(rcfg.always_jids, frozenset({GROUP_NAMED}))
        self.assertNotIn(GROUP_OTHER, rcfg.always_jids)


class SenderAllowlistTests(unittest.TestCase):
    def test_unset_or_empty_allows_every_sender(self) -> None:
        self.assertTrue(sender_is_allowed(SENDER_OTHER, frozenset()))
        self.assertTrue(sender_is_allowed("", frozenset()))
        self.assertEqual(parse_allowed_senders(""), frozenset())
        self.assertEqual(parse_allowed_senders("  ,  "), frozenset())

    def test_israeli_and_jid_forms_normalize_together(self) -> None:
        allowed = parse_allowed_senders(SENDER_A_LOCAL)
        variants = (
            SENDER_A_LOCAL,
            "+972500000001",
            "972500000001",
            "972500000001@s.whatsapp.net",
            "972500000001:12@s.whatsapp.net",
            "+972-50-000-0001",
            " 050-000-0001 ",
        )
        for sender in variants:
            self.assertTrue(
                sender_is_allowed(sender, allowed),
                msg=f"expected {sender!r} to match {SENDER_A_LOCAL}",
            )
        self.assertEqual(
            normalize_sender_identity(SENDER_A_LOCAL),
            ("phone", SENDER_A_E164),
        )
        self.assertFalse(sender_is_allowed(SENDER_OTHER, allowed))
        self.assertFalse(sender_is_allowed(f"{SENDER_OTHER}@s.whatsapp.net", allowed))

    def test_lid_senders_match_with_or_without_domain(self) -> None:
        allowed = parse_allowed_senders(f"{SENDER_LID}@lid")
        self.assertTrue(sender_is_allowed(f"{SENDER_LID}@lid", allowed))
        self.assertTrue(sender_is_allowed(f"{SENDER_LID}:7@lid", allowed))
        self.assertTrue(sender_is_allowed(SENDER_LID, allowed))
        self.assertFalse(sender_is_allowed(f"{SENDER_A_E164}@lid", allowed))
        self.assertFalse(sender_is_allowed(SENDER_A_E164, allowed))

    def test_empty_sender_does_not_match_nonempty_allowlist(self) -> None:
        allowed = parse_allowed_senders(SENDER_A_LOCAL)
        self.assertFalse(sender_is_allowed("", allowed))
        self.assertFalse(sender_is_allowed("   ", allowed))

    def test_load_relay_config_reads_allowed_senders(self) -> None:
        env = {
            "WHATSAPP_RELAY_ALLOWED_JIDS": GROUP_ALWAYS,
            "WHATSAPP_RELAY_ALLOWED_SENDERS": f"{SENDER_A_LOCAL},{SENDER_B_E164}@s.whatsapp.net",
            "GROK_WEBHOOK_URL": WEBHOOK_URL,
            "GROK_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "WHATSAPP_BRIDGE_REPLY_TOKEN": REPLY_TOKEN,
        }
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, env, clear=False):
            rcfg = load_relay_config()
        self.assertEqual(
            rcfg.allowed_senders,
            frozenset({f"p:{SENDER_A_E164}", f"p:{SENDER_B_E164}"}),
        )

        env_empty = dict(env)
        env_empty["WHATSAPP_RELAY_ALLOWED_SENDERS"] = ""
        with patch.dict(os.environ, env_empty, clear=False):
            rcfg_empty = load_relay_config()
        self.assertEqual(rcfg_empty.allowed_senders, frozenset())

    def test_media_public_url_from_reply_url_or_bind(self) -> None:
        self.assertEqual(
            media_public_url(
                "abc12345",
                reply_url="https://relay.example.invalid/reply",
                host="127.0.0.1",
                port=8787,
            ),
            "https://relay.example.invalid/media/abc12345",
        )
        self.assertEqual(
            media_public_url(
                "abc12345",
                reply_url="",
                host="127.0.0.1",
                port=8787,
            ),
            "http://127.0.0.1:8787/media/abc12345",
        )


class LoopGuardTests(unittest.TestCase):
    def test_registered_reply_is_treated_as_echo(self) -> None:
        guard = LoopGuard()
        guard.register(GROUP_NAMED, "on it", "out-99")
        self.assertTrue(
            guard.is_echo(
                chat_jid=GROUP_NAMED,
                text="on it",
                message_id="out-99",
                is_from_me=True,
            )
        )
        self.assertTrue(
            guard.is_echo(
                chat_jid=GROUP_NAMED,
                text="on it",
                message_id="other-id",
                is_from_me=True,
            )
        )

    def test_owner_message_is_not_echo_just_because_from_me(self) -> None:
        guard = LoopGuard()
        self.assertFalse(
            guard.is_echo(
                chat_jid=GROUP_NAMED,
                text="Grok hello from my phone",
                message_id="owner-1",
                is_from_me=True,
            )
        )

    def test_bot_reply_tag_is_echo(self) -> None:
        guard = LoopGuard()
        self.assertTrue(
            guard.is_echo(
                chat_jid=GROUP_NAMED,
                text="עוזר אישי: previous reply",
                message_id="tagged-1",
                is_from_me=True,
            )
        )


class WebhookPayloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_webhook_json_and_bearer_without_secret_leak(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        rcfg = _cfg(tmp)
        captured: dict = {}

        async def fake_post(url, json=None, headers=None, timeout=None):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return _FakeResponse(200, {"ok": True})

        http = MagicMock()
        http.post = AsyncMock(side_effect=fake_post)
        relay = WhatsAppRelay(rcfg, http=http)

        log_stream = []

        class _ListHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                log_stream.append(self.format(record))

        handler = _ListHandler()
        logger = logging.getLogger("bot.whatsapp_relay")
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        try:
            payload = build_webhook_payload(
                chat_jid=GROUP_NAMED,
                sender="Alex",
                text="Grok ping",
                timestamp="2026-12-24 10:00:00+00:00",
                message_id="m1",
            )
            ok = await relay.post_webhook(payload)
        finally:
            logger.removeHandler(handler)

        self.assertTrue(ok)
        self.assertEqual(captured["url"], WEBHOOK_URL)
        self.assertEqual(
            captured["json"],
            {
                "chat_jid": GROUP_NAMED,
                "sender": "Alex",
                "text": "Grok ping",
                "timestamp": "2026-12-24 10:00:00+00:00",
                "message_id": "m1",
                "is_group": True,
                "recent_messages": [],
            },
        )
        self.assertEqual(
            captured["headers"]["Authorization"], f"Bearer {WEBHOOK_SECRET}"
        )
        joined = "\n".join(log_stream)
        self.assertNotIn(WEBHOOK_SECRET, joined)
        self.assertNotIn(REPLY_TOKEN, joined)

    async def test_webhook_timeout_returns_false_without_secret(self) -> None:
        import httpx

        tmp = Path(tempfile.mkdtemp())
        rcfg = _cfg(tmp)
        http = MagicMock()
        http.post = AsyncMock(side_effect=httpx.TimeoutException("slow"))
        relay = WhatsAppRelay(rcfg, http=http)
        ok = await relay.post_webhook({"message_id": "m2", "chat_jid": GROUP_NAMED})
        self.assertFalse(ok)


class InboundPollTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "messages.db"
        _init_bridge_db(self.db)
        self.posted: list[dict] = []

        async def fake_post(url, json=None, headers=None, timeout=None):
            self.posted.append({"url": url, "json": json, "headers": headers})
            return _FakeResponse(200, {"ok": True})

        self.http = MagicMock()
        self.http.post = AsyncMock(side_effect=fake_post)
        self.rcfg = _cfg(self.tmp)
        self.state = RelayState(self.rcfg.state_path)
        # Start watermarks in the past so inserted rows are visible.
        for jid in self.rcfg.allowed_jids:
            self.state.watermarks[jid] = "2026-01-01 00:00:00+00:00"
        self.relay = WhatsAppRelay(self.rcfg, http=self.http, state=self.state)

    async def test_poll_forwards_always_group_and_named_trigger_only(self) -> None:
        _insert_message(
            self.db, msg_id="a1", chat_jid=GROUP_ALWAYS, content="no trigger here"
        )
        _insert_message(
            self.db,
            msg_id="n1",
            chat_jid=GROUP_NAMED,
            content="hello office",
            timestamp="2026-12-24 10:00:01+00:00",
        )
        _insert_message(
            self.db,
            msg_id="n2",
            chat_jid=GROUP_NAMED,
            content="גרוק מה המצב",
            timestamp="2026-12-24 10:00:02+00:00",
        )
        _insert_message(
            self.db,
            msg_id="x1",
            chat_jid=GROUP_OTHER,
            content="Grok should ignore",
            timestamp="2026-12-24 10:00:03+00:00",
        )
        await self.relay.poll_once()
        texts = [item["json"]["text"] for item in self.posted]
        self.assertEqual(texts, ["no trigger here", "גרוק מה המצב"])
        self.assertTrue(all(item["json"]["is_group"] for item in self.posted))

    async def test_poll_skips_registered_reply_echo(self) -> None:
        self.relay.loop_guard.register(GROUP_ALWAYS, "bot says hi", "echo-1")
        _insert_message(
            self.db,
            msg_id="echo-1",
            chat_jid=GROUP_ALWAYS,
            content="bot says hi",
            is_from_me=1,
        )
        _insert_message(
            self.db,
            msg_id="owner-2",
            chat_jid=GROUP_ALWAYS,
            content="owner follow-up",
            timestamp="2026-12-24 10:00:04+00:00",
            is_from_me=1,
        )
        await self.relay.poll_once()
        texts = [item["json"]["text"] for item in self.posted]
        self.assertEqual(texts, ["owner follow-up"])

    async def test_empty_sender_allowlist_forwards_any_sender(self) -> None:
        _insert_message(
            self.db,
            msg_id="any-1",
            chat_jid=GROUP_ALWAYS,
            content="from anyone",
            sender=f"{SENDER_OTHER}@s.whatsapp.net",
        )
        await self.relay.poll_once()
        self.assertEqual([item["json"]["text"] for item in self.posted], ["from anyone"])

    async def test_sender_allowlist_blocks_other_people_in_always_group(self) -> None:
        self.relay.rcfg = _cfg(
            self.tmp,
            allowed_senders=parse_allowed_senders(f"{SENDER_A_LOCAL},{SENDER_B_E164}"),
        )
        _insert_message(
            self.db,
            msg_id="ok-local",
            chat_jid=GROUP_ALWAYS,
            content="from local form",
            sender=SENDER_A_LOCAL,
            timestamp="2026-12-24 10:00:01+00:00",
        )
        _insert_message(
            self.db,
            msg_id="ok-jid",
            chat_jid=GROUP_ALWAYS,
            content="from jid form",
            sender=f"{SENDER_A_E164}:12@s.whatsapp.net",
            timestamp="2026-12-24 10:00:02+00:00",
        )
        _insert_message(
            self.db,
            msg_id="ok-plus",
            chat_jid=GROUP_ALWAYS,
            content="from plus form",
            sender="+972500000002",
            timestamp="2026-12-24 10:00:03+00:00",
        )
        _insert_message(
            self.db,
            msg_id="blocked-always",
            chat_jid=GROUP_ALWAYS,
            content="stranger in family group",
            sender=f"{SENDER_OTHER}@s.whatsapp.net",
            timestamp="2026-12-24 10:00:04+00:00",
        )
        await self.relay.poll_once()
        texts = [item["json"]["text"] for item in self.posted]
        self.assertEqual(texts, ["from local form", "from jid form", "from plus form"])
        self.assertNotIn("stranger in family group", texts)

    async def test_sender_allowlist_blocks_named_group_even_with_trigger(self) -> None:
        self.relay.rcfg = _cfg(
            self.tmp,
            allowed_senders=parse_allowed_senders(SENDER_A_E164),
        )
        _insert_message(
            self.db,
            msg_id="named-ok",
            chat_jid=GROUP_NAMED,
            content="Grok from allowed sender",
            sender=f"{SENDER_A_E164}@s.whatsapp.net",
            timestamp="2026-12-24 10:00:01+00:00",
        )
        _insert_message(
            self.db,
            msg_id="named-blocked",
            chat_jid=GROUP_NAMED,
            content="Grok from stranger",
            sender=SENDER_OTHER,
            timestamp="2026-12-24 10:00:02+00:00",
        )
        _insert_message(
            self.db,
            msg_id="named-no-trigger",
            chat_jid=GROUP_NAMED,
            content="hello from allowed sender",
            sender=SENDER_A_LOCAL,
            timestamp="2026-12-24 10:00:03+00:00",
        )
        await self.relay.poll_once()
        texts = [item["json"]["text"] for item in self.posted]
        self.assertEqual(texts, ["Grok from allowed sender"])

    async def test_sender_allowlist_matches_lid_rows(self) -> None:
        self.relay.rcfg = _cfg(
            self.tmp,
            allowed_senders=parse_allowed_senders(f"{SENDER_LID}@lid"),
        )
        _insert_message(
            self.db,
            msg_id="lid-full",
            chat_jid=GROUP_ALWAYS,
            content="lid with domain",
            sender=f"{SENDER_LID}@lid",
            timestamp="2026-12-24 10:00:01+00:00",
        )
        _insert_message(
            self.db,
            msg_id="lid-bare",
            chat_jid=GROUP_ALWAYS,
            content="lid bare digits",
            sender=SENDER_LID,
            timestamp="2026-12-24 10:00:02+00:00",
        )
        _insert_message(
            self.db,
            msg_id="lid-other",
            chat_jid=GROUP_ALWAYS,
            content="other lid",
            sender="12345678909999@lid",
            timestamp="2026-12-24 10:00:03+00:00",
        )
        await self.relay.poll_once()
        texts = [item["json"]["text"] for item in self.posted]
        self.assertEqual(texts, ["lid with domain", "lid bare digits"])

    async def test_from_me_row_needs_linked_account_on_allowlist(self) -> None:
        self.relay.rcfg = _cfg(
            self.tmp,
            allowed_senders=parse_allowed_senders(SENDER_A_E164),
        )
        _insert_message(
            self.db,
            msg_id="owner-allowed",
            chat_jid=GROUP_ALWAYS,
            content="owner typed this",
            sender=SENDER_A_E164,
            is_from_me=1,
            timestamp="2026-12-24 10:00:01+00:00",
        )
        _insert_message(
            self.db,
            msg_id="owner-empty-sender",
            chat_jid=GROUP_ALWAYS,
            content="owner with empty sender",
            sender="",
            is_from_me=1,
            timestamp="2026-12-24 10:00:02+00:00",
        )
        await self.relay.poll_once()
        texts = [item["json"]["text"] for item in self.posted]
        self.assertEqual(texts, ["owner typed this"])


class RecentMessagesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "messages.db"
        _init_bridge_db(self.db)
        self.posted: list[dict] = []

        async def fake_post(url, json=None, headers=None, timeout=None):
            if str(url).endswith("/send"):
                return _FakeResponse(200, {"success": True, "message_id": "bot-reply-1"})
            self.posted.append({"url": url, "json": json, "headers": headers})
            return _FakeResponse(200, {"ok": True})

        self.http = MagicMock()
        self.http.post = AsyncMock(side_effect=fake_post)

    def _relay(self, **overrides) -> WhatsAppRelay:
        rcfg = _cfg(self.tmp, **overrides)
        state = RelayState(rcfg.state_path)
        for jid in rcfg.allowed_jids:
            state.watermarks[jid] = "2026-01-01 00:00:00+00:00"
        return WhatsAppRelay(rcfg, http=self.http, state=state)

    def test_auto_mode_picks_all_vs_bot_only(self) -> None:
        self.assertEqual(
            resolve_context_mode(
                GROUP_ALWAYS, always_jids={GROUP_ALWAYS}, context_mode="auto"
            ),
            "all",
        )
        self.assertEqual(
            resolve_context_mode(
                GROUP_NAMED, always_jids={GROUP_ALWAYS}, context_mode="auto"
            ),
            "bot_only",
        )
        self.assertEqual(
            resolve_context_mode(
                GROUP_NAMED, always_jids={GROUP_ALWAYS}, context_mode="all"
            ),
            "all",
        )

    async def test_always_group_recent_messages_order_and_cap(self) -> None:
        relay = self._relay(context_messages=3)
        for i in range(1, 6):
            _insert_message(
                self.db,
                msg_id=f"a{i}",
                chat_jid=GROUP_ALWAYS,
                content=f"family {i}",
                timestamp=f"2026-12-24 10:00:0{i}+00:00",
            )
        await relay.poll_once()
        last = self.posted[-1]["json"]
        self.assertEqual(last["text"], "family 5")
        recent = last["recent_messages"]
        self.assertEqual([m["text"] for m in recent], ["family 2", "family 3", "family 4"])
        self.assertEqual([m["timestamp"] for m in recent], sorted(m["timestamp"] for m in recent))
        self.assertTrue(all(m["is_bot"] is False for m in recent))
        self.assertNotIn("family 5", [m["text"] for m in recent])

    async def test_triggered_group_bot_only_hides_chatter(self) -> None:
        relay = self._relay()
        _insert_message(
            self.db,
            msg_id="n1",
            chat_jid=GROUP_NAMED,
            content="private office chatter",
            timestamp="2026-12-24 10:00:01+00:00",
        )
        _insert_message(
            self.db,
            msg_id="n2",
            chat_jid=GROUP_NAMED,
            content="Grok first ask",
            timestamp="2026-12-24 10:00:02+00:00",
        )
        await relay.poll_once()
        self.assertEqual(len(self.posted), 1)
        self.assertEqual(self.posted[0]["json"]["recent_messages"], [])

        sent = await relay.send_whatsapp(GROUP_NAMED, "first answer")
        self.assertEqual(sent, "bot-reply-1")
        _insert_message(
            self.db,
            msg_id="bot-reply-1",
            chat_jid=GROUP_NAMED,
            content="first answer",
            timestamp="2026-12-24 10:00:03+00:00",
            is_from_me=1,
        )
        _insert_message(
            self.db,
            msg_id="n3",
            chat_jid=GROUP_NAMED,
            content="more private chatter",
            timestamp="2026-12-24 10:00:04+00:00",
        )
        _insert_message(
            self.db,
            msg_id="n4",
            chat_jid=GROUP_NAMED,
            content="Grok second ask",
            timestamp="2026-12-24 10:00:05+00:00",
        )
        await relay.poll_once()
        self.assertEqual([p["json"]["text"] for p in self.posted], ["Grok first ask", "Grok second ask"])
        recent = self.posted[-1]["json"]["recent_messages"]
        texts = [m["text"] for m in recent]
        self.assertEqual(texts, ["Grok first ask", "first answer"])
        self.assertEqual([m["is_bot"] for m in recent], [False, True])
        self.assertNotIn("private office chatter", texts)
        self.assertNotIn("more private chatter", texts)

    async def test_context_mode_all_includes_triggered_group_chatter(self) -> None:
        relay = self._relay(context_mode="all")
        _insert_message(
            self.db,
            msg_id="c1",
            chat_jid=GROUP_NAMED,
            content="office small talk",
            timestamp="2026-12-24 10:00:01+00:00",
        )
        _insert_message(
            self.db,
            msg_id="c2",
            chat_jid=GROUP_NAMED,
            content="Grok status?",
            timestamp="2026-12-24 10:00:02+00:00",
        )
        await relay.poll_once()
        self.assertEqual(len(self.posted), 1)
        recent = self.posted[0]["json"]["recent_messages"]
        self.assertEqual([m["text"] for m in recent], ["office small talk"])

    async def test_context_messages_zero_disables_recent(self) -> None:
        relay = self._relay(context_messages=0)
        _insert_message(
            self.db,
            msg_id="z1",
            chat_jid=GROUP_ALWAYS,
            content="earlier",
            timestamp="2026-12-24 10:00:01+00:00",
        )
        _insert_message(
            self.db,
            msg_id="z2",
            chat_jid=GROUP_ALWAYS,
            content="later",
            timestamp="2026-12-24 10:00:02+00:00",
        )
        await relay.poll_once()
        self.assertEqual(len(self.posted), 2)
        self.assertEqual(self.posted[0]["json"]["recent_messages"], [])
        self.assertEqual(self.posted[1]["json"]["recent_messages"], [])

    async def test_reply_appears_as_bot_without_looping(self) -> None:
        relay = self._relay()
        _insert_message(
            self.db,
            msg_id="t1",
            chat_jid=GROUP_NAMED,
            content="Grok ping",
            timestamp="2026-12-24 10:00:01+00:00",
        )
        await relay.poll_once()
        self.assertEqual(len(self.posted), 1)

        status, body = await relay.handle_reply(
            authorization_header=f"Bearer {REPLY_TOKEN}",
            body={"chat_jid": GROUP_NAMED, "text": "pong from bot"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

        _insert_message(
            self.db,
            msg_id="bot-reply-1",
            chat_jid=GROUP_NAMED,
            content="pong from bot",
            timestamp="2026-12-24 10:00:02+00:00",
            is_from_me=1,
        )
        _insert_message(
            self.db,
            msg_id="t2",
            chat_jid=GROUP_NAMED,
            content="Grok follow up",
            timestamp="2026-12-24 10:00:03+00:00",
        )
        await relay.poll_once()
        forwarded = [p["json"]["text"] for p in self.posted]
        self.assertEqual(forwarded, ["Grok ping", "Grok follow up"])
        recent = self.posted[-1]["json"]["recent_messages"]
        bot_rows = [m for m in recent if m["is_bot"]]
        self.assertEqual(len(bot_rows), 1)
        self.assertEqual(bot_rows[0]["text"], "pong from bot")
        self.assertEqual(bot_rows[0]["sender"], "bot")

    async def test_recent_messages_omit_blocked_senders(self) -> None:
        relay = self._relay(
            allowed_senders=parse_allowed_senders(SENDER_A_E164),
        )
        _insert_message(
            self.db,
            msg_id="ctx-ok",
            chat_jid=GROUP_ALWAYS,
            content="allowed earlier",
            sender=SENDER_A_LOCAL,
            timestamp="2026-12-24 10:00:01+00:00",
        )
        _insert_message(
            self.db,
            msg_id="ctx-blocked",
            chat_jid=GROUP_ALWAYS,
            content="blocked earlier",
            sender=SENDER_OTHER,
            timestamp="2026-12-24 10:00:02+00:00",
        )
        _insert_message(
            self.db,
            msg_id="ctx-now",
            chat_jid=GROUP_ALWAYS,
            content="allowed now",
            sender=f"{SENDER_A_E164}@s.whatsapp.net",
            timestamp="2026-12-24 10:00:03+00:00",
        )
        await relay.poll_once()
        self.assertEqual([p["json"]["text"] for p in self.posted], ["allowed earlier", "allowed now"])
        recent = self.posted[-1]["json"]["recent_messages"]
        self.assertEqual([m["text"] for m in recent], ["allowed earlier"])
        self.assertNotIn("blocked earlier", [m["text"] for m in recent])


class VoiceNoteRelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "messages.db"
        _init_bridge_db(self.db)
        self.posted: list[dict] = []
        self.downloads: list[dict] = []
        self.audio_path = self.tmp / "voice.ogg"
        self.audio_path.write_bytes(VOICE_BYTES)

        async def fake_post(url, json=None, headers=None, timeout=None):
            target = str(url)
            if target.endswith("/download"):
                self.downloads.append({"url": url, "json": json})
                return _FakeResponse(
                    200,
                    {
                        "success": True,
                        "path": str(self.audio_path),
                        "filename": "voice.ogg",
                    },
                )
            self.posted.append({"url": url, "json": json, "headers": headers})
            return _FakeResponse(200, {"ok": True})

        self.http = MagicMock()
        self.http.post = AsyncMock(side_effect=fake_post)
        self.rcfg = _cfg(
            self.tmp,
            reply_url="https://relay.example.invalid/reply",
        )
        self.state = RelayState(self.rcfg.state_path)
        for jid in self.rcfg.allowed_jids:
            self.state.watermarks[jid] = "2026-01-01 00:00:00+00:00"
        self.relay = WhatsAppRelay(self.rcfg, http=self.http, state=self.state)
        self.server = TestServer(self.relay.build_app())
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()

    def _insert_voice(
        self,
        *,
        msg_id: str,
        chat_jid: str,
        sender: str = SENDER_A_E164,
        media_type: str = "audio",
        timestamp: str = "2026-12-24 10:00:00+00:00",
        content: str = "",
    ) -> None:
        _insert_message(
            self.db,
            msg_id=msg_id,
            chat_jid=chat_jid,
            content=content,
            sender=sender,
            timestamp=timestamp,
            media_type=media_type,
            filename="voice.ogg",
        )

    async def test_voice_note_forwarded_in_always_group(self) -> None:
        self._insert_voice(msg_id="v-always", chat_jid=GROUP_ALWAYS)
        await self.relay.poll_once()
        self.assertEqual(len(self.posted), 1)
        payload = self.posted[0]["json"]
        self.assertEqual(payload["chat_jid"], GROUP_ALWAYS)
        self.assertEqual(payload["message_id"], "v-always")
        self.assertEqual(payload["media_type"], "audio")
        self.assertEqual(payload["media_mime"], "audio/ogg")
        self.assertTrue(payload["media_url"].startswith("https://relay.example.invalid/media/"))
        self.assertEqual(self.downloads[0]["json"]["message_id"], "v-always")
        self.assertEqual(self.downloads[0]["json"]["chat_jid"], GROUP_ALWAYS)

        media_id = payload["media_url"].rsplit("/", 1)[-1]
        unauth = await self.client.get(f"/media/{media_id}")
        self.assertEqual(unauth.status, 401)
        bad = await self.client.get(
            f"/media/{media_id}",
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(bad.status, 401)
        missing = await self.client.get(
            "/media/not-a-registered-id",
            headers={"Authorization": f"Bearer {REPLY_TOKEN}"},
        )
        self.assertEqual(missing.status, 404)
        traversal = await self.client.get(
            "/media/../../etc/passwd",
            headers={"Authorization": f"Bearer {REPLY_TOKEN}"},
        )
        self.assertIn(traversal.status, {404, 400})
        ok = await self.client.get(
            f"/media/{media_id}",
            headers={"Authorization": f"Bearer {REPLY_TOKEN}"},
        )
        self.assertEqual(ok.status, 200)
        self.assertEqual(ok.content_type, "audio/ogg")
        self.assertEqual(await ok.read(), VOICE_BYTES)

    async def test_voice_note_ignored_in_named_group(self) -> None:
        self._insert_voice(msg_id="v-named", chat_jid=GROUP_NAMED, content="Grok listen")
        await self.relay.poll_once()
        self.assertEqual(self.posted, [])
        self.assertEqual(self.downloads, [])

    async def test_ptt_media_type_also_counts_as_voice(self) -> None:
        self._insert_voice(msg_id="v-ptt", chat_jid=GROUP_ALWAYS, media_type="ptt")
        await self.relay.poll_once()
        self.assertEqual(len(self.posted), 1)
        self.assertEqual(self.posted[0]["json"]["media_type"], "audio")

    async def test_voice_note_blocked_for_non_allowed_sender(self) -> None:
        self.relay.rcfg = _cfg(
            self.tmp,
            reply_url="https://relay.example.invalid/reply",
            allowed_senders=parse_allowed_senders(SENDER_A_E164),
        )
        self._insert_voice(
            msg_id="v-blocked",
            chat_jid=GROUP_ALWAYS,
            sender=SENDER_OTHER,
        )
        self._insert_voice(
            msg_id="v-allowed",
            chat_jid=GROUP_ALWAYS,
            sender=SENDER_A_LOCAL,
            timestamp="2026-12-24 10:00:01+00:00",
        )
        await self.relay.poll_once()
        self.assertEqual([p["json"]["message_id"] for p in self.posted], ["v-allowed"])
        self.assertEqual([d["json"]["message_id"] for d in self.downloads], ["v-allowed"])

    async def test_media_401_when_token_unset(self) -> None:
        self.relay.rcfg = _cfg(self.tmp, reply_token="")
        resp = await self.client.get(
            "/media/anything1",
            headers={"Authorization": "Bearer anything"},
        )
        self.assertEqual(resp.status, 401)


class ReplyEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.rcfg = _cfg(self.tmp)
        self.sends: list[dict] = []

        async def fake_post(url, json=None, headers=None, timeout=None):
            self.sends.append({"url": url, "json": json})
            return _FakeResponse(200, {"success": True, "message_id": "sent-1"})

        self.http = MagicMock()
        self.http.post = AsyncMock(side_effect=fake_post)
        self.relay = WhatsAppRelay(self.rcfg, http=self.http)
        self.server = TestServer(self.relay.build_app())
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()

    async def test_health_has_no_secrets(self) -> None:
        resp = await self.client.get("/health")
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["ok"], True)
        dumped = json.dumps(body)
        self.assertNotIn(WEBHOOK_SECRET, dumped)
        self.assertNotIn(REPLY_TOKEN, dumped)

    async def test_reply_401_missing_and_bad_auth(self) -> None:
        resp = await self.client.post(
            "/reply", json={"chat_jid": GROUP_NAMED, "text": "hi"}
        )
        self.assertEqual(resp.status, 401)
        resp = await self.client.post(
            "/reply",
            json={"chat_jid": GROUP_NAMED, "text": "hi"},
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(resp.status, 401)
        self.assertEqual(self.sends, [])

    async def test_reply_401_when_token_unset(self) -> None:
        self.relay.rcfg = _cfg(self.tmp, reply_token="")
        resp = await self.client.post(
            "/reply",
            json={"chat_jid": GROUP_NAMED, "text": "hi"},
            headers={"Authorization": "Bearer anything"},
        )
        self.assertEqual(resp.status, 401)

    async def test_reply_400_invalid_payload(self) -> None:
        headers = {"Authorization": f"Bearer {REPLY_TOKEN}"}
        resp = await self.client.post("/reply", json={"chat_jid": GROUP_NAMED}, headers=headers)
        self.assertEqual(resp.status, 400)
        resp = await self.client.post("/reply", data="not-json", headers=headers)
        self.assertEqual(resp.status, 400)
        self.assertEqual(self.sends, [])

    async def test_reply_403_jid_not_allowlisted(self) -> None:
        resp = await self.client.post(
            "/reply",
            json={"chat_jid": GROUP_OTHER, "text": "nope"},
            headers={"Authorization": f"Bearer {REPLY_TOKEN}"},
        )
        self.assertEqual(resp.status, 403)
        self.assertEqual(self.sends, [])

    async def test_reply_200_sends_and_registers_loop_guard(self) -> None:
        resp = await self.client.post(
            "/reply",
            json={"jid": GROUP_NAMED, "message": "hello from grok"},
            headers={"Authorization": f"Bearer {REPLY_TOKEN}"},
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(len(self.sends), 1)
        self.assertEqual(
            self.sends[0]["json"],
            {"recipient": GROUP_NAMED, "message": "hello from grok"},
        )
        self.assertTrue(
            self.relay.loop_guard.is_echo(
                chat_jid=GROUP_NAMED,
                text="hello from grok",
                message_id="sent-1",
                is_from_me=True,
            )
        )

    def test_parse_aliases_and_token_compare(self) -> None:
        self.assertEqual(
            parse_reply_payload({"chat_jid": GROUP_NAMED, "text": "a"}),
            (GROUP_NAMED, "a"),
        )
        self.assertEqual(
            parse_reply_payload({"jid": GROUP_NAMED, "message": "b"}),
            (GROUP_NAMED, "b"),
        )
        self.assertIsNone(parse_reply_payload({"chat_jid": GROUP_NAMED, "text": "  "}))
        self.assertTrue(tokens_equal(REPLY_TOKEN, REPLY_TOKEN))
        self.assertFalse(tokens_equal("short", REPLY_TOKEN))
        self.assertFalse(tokens_equal(REPLY_TOKEN, ""))

    def test_validate_fails_closed_without_secrets(self) -> None:
        rcfg = _cfg(self.tmp, webhook_secret="", reply_token="", allowed_jids=frozenset())
        errors = validate_relay_config(rcfg)
        self.assertTrue(any("ALLOWED_JIDS" in e for e in errors))
        self.assertTrue(any("WEBHOOK_SECRET" in e for e in errors))
        self.assertTrue(any("REPLY_TOKEN" in e for e in errors))
        joined = " ".join(errors)
        self.assertNotIn(WEBHOOK_SECRET, joined)


if __name__ == "__main__":
    unittest.main()
