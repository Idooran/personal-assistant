"""Shared Notion tasks: one database, reminders, and the tasks-only tool lock."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from bot.mcp_setup import sync_cursor_skills
from bot.notion_tasks import (
    TasksConfig,
    load_tasks_config,
    needs_reminder,
    open_tasks,
    page_in_tasks_database,
    query_database,
    resolve_report_jid,
    select_due_reminders,
    visible_tasks,
)
from bot.task_reminder import (
    Task,
    remember_digest,
    remember_list,
    render_message,
    resolve_task_key,
    save_memory,
)
from bot.tool_policy import (
    SELF_TASK_TOOLS,
    TASKS_ONLY,
    TASKS_ONLY_BUILTIN_NAMES,
    assess_gateway_request,
    build_tasks_only_policy_rules,
    filter_self_tool_names,
    gateway_mcp_call_allowed,
    gateway_mcp_load_allowed,
    overlay_mcp_env,
    tool_policy_for_chat,
)

IL = ZoneInfo("Asia/Jerusalem")
DB = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
OTHER = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
FAMILY = "family@g.us"
PRIVATE = "private@g.us"


def _cfg(**kwargs) -> TasksConfig:
    base = dict(
        database_id=DB,
        owners=("אני", "בת זוג"),
        categories=("קניות", "תינוק", "אישי", "בית"),
        done_names=frozenset({"הושלם", "done"}),
        done_write="הושלם",
        open_status="לביצוע",
        default_due_time="09:00",
        lookback_hours=168,
    )
    base.update(kwargs)
    return TasksConfig(**base)


def _page(page_id, title, *, owner="", category="", due="", status="לביצוע"):
    def sel(name):
        return {"type": "select", "select": {"name": name} if name else None}

    return {
        "id": page_id,
        "properties": {
            "Task": {"type": "title", "title": [{"plain_text": title}]},
            "Owner": sel(owner),
            "Category": sel(category),
            "Due": {"type": "date", "date": {"start": due} if due else None},
            "Status": {"type": "status", "status": {"name": status} if status else None},
        },
    }


def test_query_hits_only_the_tasks_database(monkeypatch):
    calls = []

    def fake(token, method, path, payload=None):
        calls.append((method, path))
        assert "search" not in path
        assert "blocks" not in path
        assert DB in path
        return {
            "results": [
                _page("11111111111111111111111111111111", "חלב", category="קניות", due="2026-12-20"),
                _page("22222222222222222222222222222222", "גמור", status="הושלם"),
            ],
            "has_more": False,
        }

    monkeypatch.setattr("bot.notion_tasks.notion_request", fake)
    tasks = query_database("token", _cfg())
    assert [t.title for t in open_tasks(tasks, _cfg())] == ["חלב"]
    assert calls == [("POST", f"/databases/{DB}/query")]


def test_add_task_writes_only_the_tasks_database(monkeypatch):
    calls = []

    def fake(token, method, path, payload=None):
        calls.append((method, path, payload))
        if method == "GET":
            return {
                "properties": {
                    "Task": {"type": "title"},
                    "Owner": {"type": "select"},
                    "Category": {"type": "select"},
                    "Due": {"type": "date"},
                    "Status": {"type": "status"},
                }
            }
        return {"id": "created"}

    monkeypatch.setattr("bot.notion_tasks.notion_request", fake)
    from bot.notion_tasks import add_task

    text = add_task(
        title="חלב",
        owner="אני",
        category="קניות",
        due="2026-12-20",
        token="test-token",
        cfg=_cfg(),
    )
    assert "חלב" in text
    assert calls[0][0:2] == ("GET", f"/databases/{DB}")
    assert calls[1][0:2] == ("POST", "/pages")
    parent = calls[1][2]["parent"]["database_id"]
    assert parent == DB
    assert all("search" not in path for _, path, _ in calls)
    rejected = add_task(title="x", category="לא קיים", token="test-token", cfg=_cfg())
    assert "לא ברשימה" in rejected


def test_digest_groups_by_category_and_skips_snoozed(tmp_path, monkeypatch):
    monkeypatch.setenv("TASKS_CATEGORIES", "קניות,תינוק,אישי,בית")
    monkeypatch.setenv("BOT_DATA_DIR", str(tmp_path))
    tasks = [
        Task(page_id="p1", title="חלב", owner="אני", category="קניות", due_raw="2026-12-20"),
        Task(page_id="p2", title="טיטול", owner="בת זוג", category="תינוק", due_raw="2026-12-21T14:30:00"),
        Task(page_id="p3", title="מנורה", owner="אני", category="בית"),
    ]
    save_memory(
        {"snoozes": {"p2": {"until": "2026-12-31", "title": "טיטול"}}, "last_digest": {"date": "", "items": []}},
        tmp_path / "task_memory.json",
    )
    shown, hidden = visible_tasks(tasks, _cfg(), datetime(2026, 12, 15, tzinfo=IL).date(), tmp_path / "task_memory.json")
    assert hidden == 1
    assert [t.title for t in shown] == ["חלב", "מנורה"]
    text = render_message(shown, hidden, datetime(2026, 12, 15, tzinfo=IL).date())
    assert text.index("*קניות*") < text.index("*בית*")
    assert "חלב — אני — 20/12" in text
    assert "מנורה — אני" in text
    assert "טיטול" not in text
    assert "איפה אני יכול לעזור" not in text
    assert "בדחייה: 1" in text


def test_due_reminder_once_then_again_if_redated():
    cfg = _cfg()
    now = datetime(2026, 12, 20, 9, 0, tzinfo=IL)
    task = Task(page_id="p1", title="חלב", due_raw="2026-12-20", category="קניות", owner="אני")
    memory = {"snoozes": {}, "reminders": {}}
    assert needs_reminder(task, memory, now, cfg)
    assert not needs_reminder(task, memory, datetime(2026, 12, 20, 8, 59, tzinfo=IL), cfg)
    memory["reminders"]["p1"] = {"due": "2026-12-20"}
    assert not needs_reminder(task, memory, now, cfg)
    moved = Task(page_id="p1", title="חלב", due_raw="2026-12-21T15:00:00")
    later = datetime(2026, 12, 21, 15, 0, tzinfo=IL)
    assert needs_reminder(moved, memory, later, cfg)
    snoozed = {"snoozes": {"p1": {"until": "2026-12-21"}}, "reminders": {}}
    assert not needs_reminder(task, snoozed, now, cfg)
    old = Task(page_id="p9", title="ישן", due_raw="2026-01-01")
    assert not needs_reminder(old, memory, now, cfg)
    timed = Task(page_id="p4", title="שיחה", due_raw="2026-12-20T18:30:00+02:00")
    assert needs_reminder(timed, memory, datetime(2026, 12, 20, 18, 30, tzinfo=IL), cfg)
    assert select_due_reminders(
        [moved],
        {"snoozes": {}, "reminders": {"p1": {"due": "2026-12-20"}}},
        later,
        cfg,
    ) == [moved]


def test_script_send_is_tagged_so_it_does_not_wake_the_bot(monkeypatch):
    sent = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake(req, timeout=30):
        sent["body"] = json.loads(req.data.decode())
        return Resp()

    monkeypatch.setattr("urllib.request.urlopen", fake)
    from bot.notion_tasks import send_whatsapp

    assert send_whatsapp(FAMILY, "משימות פתוחות\nלדחות: עוזרי תדחה את 1")
    assert sent["body"]["recipient"] == FAMILY
    assert sent["body"]["message"].startswith("עוזר אישי:")


def test_family_jid_env_wins_over_name_lookup(monkeypatch):
    monkeypatch.setenv("TASKS_FAMILY_GROUP_JID", FAMILY)
    def boom(*_a, **_k):
        raise AssertionError("lookup should not run")
    monkeypatch.setattr("bot.notion_tasks.lookup_group_by_name", boom)
    assert resolve_report_jid() == FAMILY


def test_report_jid_falls_back_to_group_name(monkeypatch):
    monkeypatch.delenv("TASKS_FAMILY_GROUP_JID", raising=False)
    monkeypatch.setenv("TASKS_FAMILY_GROUP_NAME", "עוזר אישי")
    monkeypatch.setattr("bot.notion_tasks.lookup_group_by_name", lambda name: FAMILY if name == "עוזר אישי" else None)
    assert resolve_report_jid() == FAMILY


def test_tasks_only_chat_cannot_call_other_tools():
    assert tool_policy_for_chat(FAMILY, frozenset({FAMILY})) == TASKS_ONLY
    assert tool_policy_for_chat(PRIVATE, frozenset({FAMILY})) is None
    assert "schedule_task" not in SELF_TASK_TOOLS
    assert "run_command" not in TASKS_ONLY_BUILTIN_NAMES
    assert filter_self_tool_names(
        ["schedule_task", "add_task", "request_bot_restart", "snooze_task"],
        policy=TASKS_ONLY,
    ) == ["add_task", "snooze_task"]

    def denied(server, tool, arguments):
        gate = assess_gateway_request(
            server, tool, arguments, policy=TASKS_ONLY, database_id=DB
        )
        assert gate.allowed is False
        return gate.reason

    assert "gmail" in denied("gmail-personal", "send", {})
    assert denied("wolt", "order", {"confirm": True})
    assert denied("notion-personal", "API-post-search", {"query": "x"})
    assert denied(
        "notion-personal",
        "API-post-database-query",
        {"database_id": OTHER},
    )
    assert denied("notion-personal", "API-delete-a-block", {"block_id": "x"})
    missing = assess_gateway_request(
        "notion-personal", "API-post-page", {"parent": {"database_id": DB}},
        policy=TASKS_ONLY, database_id="",
    )
    assert missing.allowed is False

    ok = assess_gateway_request(
        "notion-personal",
        "API-post-database-query",
        {"database_id": DB},
        policy=TASKS_ONLY,
        database_id=DB,
    )
    assert ok.allowed and not ok.check_page_id
    created = assess_gateway_request(
        "notion-personal",
        "API-post-page",
        {"parent": {"database_id": DB}},
        policy=TASKS_ONLY,
        database_id=DB,
    )
    assert created.allowed
    page = assess_gateway_request(
        "notion-personal",
        "API-patch-page",
        {"page_id": "page-1"},
        policy=TASKS_ONLY,
        database_id=DB,
    )
    assert page.allowed and page.check_page_id == "page-1"
    assert gateway_mcp_load_allowed({"server": "wolt"}) is False
    assert gateway_mcp_load_allowed({"server": "notion-personal"}) is True
    assert gateway_mcp_call_allowed(
        {"server": "wolt", "tool": "order", "arguments": {}},
        database_id=DB,
    ) is False
    assert gateway_mcp_call_allowed(
        {"server": "gmail-personal", "tool": "send_email", "arguments": {}},
        database_id=DB,
    ) is False
    assert gateway_mcp_call_allowed(
        {
            "server": "notion-personal",
            "tool": "API-post-database-query",
            "arguments": {"database_id": DB},
        },
        database_id=DB,
    ) is True
    # Unrestricted chats are not filtered.
    assert assess_gateway_request(
        "wolt", "order", {}, policy=None, database_id=DB
    ).allowed


def test_antigravity_policy_denies_non_task_tools():
    class Server:
        def __init__(self, name):
            self.name = name

    class Api:
        def deny_all(self):
            return ("deny", "*")

        def allow(self, tool, mcp_tools=None, *, when=None, name=""):
            return ("allow", getattr(tool, "name", tool), tuple(mcp_tools or ()), when, name)

    rules = build_tasks_only_policy_rules(Api(), [
        Server("uri-assistant-self"),
        Server("mcp-gateway"),
    ])
    assert rules[0] == ("deny", "*")
    self_rule = next(r for r in rules if r[1] == "uri-assistant-self")
    assert "schedule_task" not in self_rule[2]
    assert "add_task" in self_rule[2]
    assert "run_command" not in self_rule[2]
    call_rule = next(
        r for r in rules
        if len(r) > 2 and r[1] == "mcp-gateway" and "mcp_call" in r[2]
    )
    assert call_rule[3]({"server": "wolt", "tool": "order", "arguments": {}}) is False
    assert call_rule[3]({
        "server": "notion-personal",
        "tool": "API-post-search",
        "arguments": {"query": "mail"},
    }) is False
    load_rule = next(r for r in rules if len(r) > 2 and "mcp_load" in r[2])
    assert load_rule[3]({"server": "google-calendar"}) is False
    assert any(r[1] == "finish" for r in rules)


def test_page_parent_must_be_tasks_db(monkeypatch):
    def fake(token, method, path, payload=None):
        assert method == "GET"
        assert path.startswith("/pages/")
        parent = DB if path.endswith("good") else OTHER
        return {"parent": {"database_id": parent}}

    monkeypatch.setattr("bot.notion_tasks.notion_request", fake)
    assert page_in_tasks_database("good", DB, token="not-a-real-token")
    assert not page_in_tasks_database("bad", DB, token="not-a-real-token")
    assert not page_in_tasks_database("good", DB, token="")


def test_overlay_is_per_turn_not_process_global(monkeypatch):
    monkeypatch.setenv("NOTION_PERSONAL_TOKEN", "test-token-not-real")
    monkeypatch.setenv("NOTION_TASKS_DATABASE_ID", DB)
    locked = overlay_mcp_env({"BOT_DATA_DIR": "/tmp/data"}, TASKS_ONLY)
    assert locked["BOT_TOOL_POLICY"] == TASKS_ONLY
    assert locked["NOTION_TASKS_DATABASE_ID"] == DB
    assert locked["NOTION_PERSONAL_TOKEN"] == "test-token-not-real"
    private = overlay_mcp_env({}, None)
    assert "BOT_TOOL_POLICY" not in private
    assert "BOT_TOOL_POLICY" not in __import__("os").environ


def test_skill_sync_copies_into_cursor_skills(tmp_path):
    src = tmp_path / "skills" / "shared-tasks"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text("hello tasks\n", encoding="utf-8")
    (tmp_path / "skills" / "shared-tasks" / ".env").write_text("secret\n", encoding="utf-8")
    names = sync_cursor_skills(tmp_path)
    assert names == ["shared-tasks"]
    copied = tmp_path / ".cursor" / "skills" / "shared-tasks" / "SKILL.md"
    assert copied.read_text(encoding="utf-8") == "hello tasks\n"
    assert not (tmp_path / ".cursor" / "skills" / "shared-tasks" / ".env").exists()


def test_scheduler_bypasses_agent_for_due_script():
    text = Path("bot/scheduler.py").read_text(encoding="utf-8")
    assert 'elif "task_due_whatsapp.py" in prompt:' in text
    assert "running due reminders directly (bypass agent)" in text
    assert "task_due_whatsapp.py" in text


def test_newest_list_wins_for_numbers(tmp_path):
    path = tmp_path / "task_memory.json"
    remember_digest(
        [Task(page_id="digest", title="ישן")],
        path=path,
    )
    # Force the digest stamp earlier than the chat list.
    data = json.loads(path.read_text(encoding="utf-8"))
    data["last_digest"]["at"] = "2026-12-01T00:00:00"
    path.write_text(json.dumps(data), encoding="utf-8")
    remember_list([Task(page_id="chat", title="חדש")], path=path)
    assert resolve_task_key("1", json.loads(path.read_text(encoding="utf-8"))) == "chat"


def test_load_config_parses_tasks_only_jids(monkeypatch):
    monkeypatch.setenv("WHATSAPP_TASKS_ONLY_GROUPS", f"{FAMILY}, {PRIVATE}")
    monkeypatch.setenv("BOT_DATA_DIR", "/tmp/assistant-test-data")
    from bot.config import load_config

    cfg = load_config()
    assert cfg.whatsapp_tasks_only_groups == frozenset({FAMILY, PRIVATE})


def test_categories_come_from_env(monkeypatch):
    monkeypatch.setenv("TASKS_CATEGORIES", "קניות,גינה")
    monkeypatch.setenv("NOTION_TASKS_DATABASE_ID", DB)
    cfg = load_tasks_config()
    assert cfg.categories == ("קניות", "גינה")
    assert cfg.database_id == DB
