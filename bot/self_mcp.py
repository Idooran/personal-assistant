"""Self-MCP server — exposes scheduling tools to cursor-agent.

cursor-agent spawns this as an MCP over stdio. The tools write to the shared
SQLite DB; the main bot's scheduler picks up new rows and registers jobs.

Run as: `python -m bot.self_mcp`  (registered in .cursor/mcp.json)
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from .db import DB
from .notion_tasks import add_task, complete_task, list_tasks_text, load_tasks_config
from .task_reminder import list_snoozes, snooze_task, unsnooze_task
from .tool_policy import SELF_TASK_TOOLS, tasks_only_enabled

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent

server: Server = Server("uri-assistant-self")


def _data_dir() -> Path:
    """Same resolution as load_config / _db — cursor-agent spawns this MCP
    without going through load_config(), so we re-read bot/.env here."""
    env_path = REPO_ROOT / "bot" / ".env"
    if env_path.exists():
        load_dotenv(env_path)
    data_dir = Path(os.environ.get("BOT_DATA_DIR", "bot/data"))
    if not data_dir.is_absolute():
        data_dir = REPO_ROOT / data_dir
    return data_dir


def _db() -> DB:
    """Minimal DB connect — avoids full load_config() which would fail here
    since cursor-agent spawns this MCP without our Slack env vars. We only
    need the sqlite path."""
    return DB(_data_dir() / "bot.sqlite3")


def _resolve_group(spec: str) -> str | None:
    """Resolve a `whatsapp_group` arg (a JID or a group name) to a JID.

    JIDs (contain '@') pass through; names are looked up in the bridge `chats`
    table (most-recently-active match). Returns None if a name can't be
    resolved. Kept inline (not imported from whatsapp_listener) so this MCP
    subprocess stays lean and starts fast.
    """
    spec = (spec or "").strip()
    if not spec:
        return None
    if "@" in spec:
        return spec
    messages_db = Path(os.environ.get(
        "WHATSAPP_MESSAGES_DB",
        str(Path.home() / "tools/whatsapp-mcp/whatsapp-bridge/store/messages.db"),
    ))
    if not messages_db.exists():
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
    except sqlite3.Error:
        return None
    for r in rows:
        if (r["name"] or "").strip() == spec:
            return r["jid"]
    return None


def _option_line(label: str, values: tuple[str, ...]) -> str:
    if not values:
        return ""
    return f" {label}: {', '.join(values)}."


def _crud_tools() -> list[Tool]:
    cfg = load_tasks_config()
    owners = _option_line("Owners", cfg.owners)
    categories = _option_line("Categories", cfg.categories)
    return [
        Tool(
            name="add_task",
            description=(
                "Add one row to the shared Notion Tasks database "
                "(NOTION_TASKS_DATABASE_ID only). "
                f"title is the Task name.{owners}{categories} "
                "due is YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS (Asia/Jerusalem). "
                "Date-only rows remind at TASKS_DUE_DEFAULT_TIME. "
                "Do not use this for any other Notion database."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "owner": {"type": "string"},
                    "category": {"type": "string"},
                    "due": {"type": "string", "description": "YYYY-MM-DD or ISO datetime"},
                    "status": {"type": "string"},
                },
                "required": ["title"],
            },
        ),
        Tool(
            name="list_tasks",
            description=(
                "List open tasks from the shared Notion Tasks database, "
                "grouped by category, with owner and due. Optional filters: "
                f"category, owner.{categories}{owners} "
                "Snoozed tasks are hidden. include_done lists completed rows too."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "category": {"type": "string"},
                    "owner": {"type": "string"},
                    "include_done": {"type": "boolean", "default": False},
                },
            },
        ),
        Tool(
            name="complete_task",
            description=(
                "Mark one open Tasks-database row done. key is the number from "
                "the latest list_tasks or Saturday digest, the title, or the page id."
            ),
            inputSchema={
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
            },
        ),
    ]


@server.list_tools()
async def list_tools() -> list[Tool]:
    tools = [
        Tool(
            name="schedule_task",
            description=(
                "Schedule a future task. At the given time the bot invokes the "
                "agent with `prompt` and delivers the result. By default the "
                "result is posted to #uri-assistant (Slack); pass `whatsapp_group` "
                "to instead deliver it to a WhatsApp group (use this when the user "
                "asked from WhatsApp — pass the JID of the group they asked in, or "
                "the name of another group they specify). Use `when` as either an "
                "ISO datetime in Asia/Jerusalem (e.g. '2026-04-20T09:00:00') for a "
                "one-shot, or 'cron:<expr>' for recurring. WARNING: APScheduler's "
                "day-of-week is 0=Mon, 1=Tue, ..., 5=Sat, 6=Sun (NOT Unix cron's "
                "0=Sun..6=Sat). Prefer day names: 'cron:0 9 * * mon-fri' (weekdays "
                "9am), 'cron:0 20 * * sat' (Saturday 20:00). DELIVERY: when "
                "`whatsapp_group` is set, the scheduler posts the fired prompt's "
                "REPLY to that group — so write the prompt to PRODUCE the final "
                "message as its reply, and do NOT also send it yourself (a script "
                "that sends to WhatsApp + the scheduler posting the reply = two "
                "messages). Only set silent=true if the fired task fully delivers "
                "its own output (then the scheduler stays quiet on success; "
                "failures are logged/Slacked). The fired prompt runs in a FRESH "
                "agent session with no chat history, so make it self-contained, "
                "concise, and final — no 'want me to dig in?' follow-up questions "
                "(no one is there to answer)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "when": {
                        "type": "string",
                        "description": "ISO datetime or 'cron:<expr>'",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "The prompt to run when the task fires",
                    },
                    "description": {
                        "type": "string",
                        "description": "Optional short human-readable description",
                    },
                    "whatsapp_group": {
                        "type": "string",
                        "description": (
                            "Deliver the result to this WhatsApp group instead of "
                            "Slack. Either a group JID ('…@g.us') or the exact group "
                            "name as it appears in WhatsApp (resolved to a JID). "
                            "Omit for Slack delivery."
                        ),
                    },
                    "silent": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "If true, the scheduler won't auto-post the agent's "
                            "result to #uri-assistant on success. Failures are "
                            "still posted. Implied when whatsapp_group is set."
                        ),
                    },
                },
                "required": ["when", "prompt"],
            },
        ),
        Tool(
            name="list_scheduled_tasks",
            description="List all scheduled tasks (pending, registered, and optionally done).",
            inputSchema={
                "type": "object",
                "properties": {
                    "include_done": {"type": "boolean", "default": False},
                },
            },
        ),
        Tool(
            name="cancel_scheduled_task",
            description="Cancel a scheduled task by its numeric id.",
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                },
                "required": ["id"],
            },
        ),
        Tool(
            name="snooze_task",
            description=(
                "Hide a personal Notion task from the daily WhatsApp reminder "
                "through a date (inclusive, Asia/Jerusalem). The next morning "
                "it shows up again. `key` is the number from the last reminder "
                "(1, 2, ...), the task title, or the Notion page id. "
                "`until` is YYYY-MM-DD."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "until": {"type": "string", "description": "YYYY-MM-DD"},
                    "note": {"type": "string"},
                },
                "required": ["key", "until"],
            },
        ),
        Tool(
            name="unsnooze_task",
            description=(
                "Put a snoozed personal Notion task back on the daily reminder. "
                "`key` is the number, title, or page id, same as snooze_task."
            ),
            inputSchema={
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
            },
        ),
        Tool(
            name="list_task_snoozes",
            description="List snoozed personal Notion tasks, including ones whose date has passed.",
            inputSchema={"type": "object", "properties": {}},
        ),
        *_crud_tools(),
        Tool(
            name="request_bot_restart",
            description=(
                "Request a full restart of the uri-assistant systemd service "
                "(Slack listener + scheduler). Use after deploying code on the "
                "VM or when a clean process restart is required. The restart "
                "is DEFERRED: it will only apply after all in-flight cursor-"
                "agent runs (including yours) finish, so it is safe to call "
                "mid-conversation - your reply will be delivered to Slack "
                "first. Causes a few seconds of downtime once it applies. "
                "On the VM: touches `.restart_requested` in the bot data "
                "dir; bot.restart_watcher drains active runs and then writes "
                "`.restart_apply`, which is what systemd's path watcher "
                "(uri-assistant-restart.path) fires on. When invoked from a "
                "non-VM host (e.g. the user's laptop) the local mcp.json should "
                "set SELF_MCP_RESTART_COMMAND to a shell command (typically "
                "an SSH wrapper) that touches `.restart_requested` on the "
                "VM; this MCP runs that command instead. Does not use sudo "
                "on either side."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
    ]
    if tasks_only_enabled():
        tools = [tool for tool in tools if tool.name in SELF_TASK_TOOLS]
    return tools


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    if tasks_only_enabled() and name not in SELF_TASK_TOOLS:
        return [TextContent(
            type="text",
            text="ERROR: this chat can only use task tools",
        )]
    if name == "add_task":
        return [TextContent(type="text", text=add_task(
            title=str(arguments.get("title") or ""),
            owner=str(arguments.get("owner") or ""),
            category=str(arguments.get("category") or ""),
            due=str(arguments.get("due") or ""),
            status=str(arguments.get("status") or ""),
        ))]
    if name == "list_tasks":
        return [TextContent(type="text", text=list_tasks_text(
            category=str(arguments.get("category") or ""),
            owner=str(arguments.get("owner") or ""),
            include_done=bool(arguments.get("include_done", False)),
        ))]
    if name == "complete_task":
        return [TextContent(
            type="text",
            text=complete_task(str(arguments.get("key") or "")),
        )]
    if name == "request_bot_restart":
        return await _request_bot_restart()

    db = _db()
    if name == "schedule_task":
        when = str(arguments["when"]).strip()
        prompt = str(arguments["prompt"]).strip()
        description = arguments.get("description")
        silent = bool(arguments.get("silent", False))
        target_jid: str | None = None
        group_arg = arguments.get("whatsapp_group")
        if group_arg:
            target_jid = _resolve_group(str(group_arg))
            if not target_jid:
                return [TextContent(type="text", text=(
                    f"Could not resolve whatsapp_group={group_arg!r} to a group "
                    "JID. Pass the exact group name as it appears in WhatsApp, or "
                    "its JID ('…@g.us')."
                ))]
            # NOTE: do NOT force silent here. With a group set, the scheduler
            # posts the fired prompt's REPLY to that group. Forcing silent would
            # suppress that delivery; and pairing silent with a self-sending
            # script double-posts (script sends + scheduler posts narration).
            # `silent` stays as the caller passed it (see the tool description).
        if when.startswith("cron:"):
            _ = when[5:].strip()  # APScheduler will re-parse; shape-check only
        else:
            try:
                datetime.fromisoformat(when)
            except ValueError as e:
                return [TextContent(type="text", text=f"Invalid ISO datetime: {e}")]
        task_id = db.add_scheduled(
            when, prompt, description, silent=silent, target_chat_jid=target_jid
        )
        if target_jid:
            dest = f" → WhatsApp {target_jid}"
        elif silent:
            dest = " (silent)"
        else:
            dest = ""
        return [TextContent(
            type="text",
            text=f"Scheduled task #{task_id} for {when}{dest}.",
        )]

    if name == "list_scheduled_tasks":
        include_done = bool(arguments.get("include_done", False))
        rows = db.list_scheduled(include_done=include_done)
        if not rows:
            return [TextContent(type="text", text="No scheduled tasks.")]
        lines = []
        for r in rows:
            keys = r.keys()
            dest = ""
            if "target_chat_jid" in keys and r["target_chat_jid"]:
                dest = f" →wa:{r['target_chat_jid']}"
            lines.append(
                f"#{r['id']} [{r['status']}] {r['schedule']}{dest} — {r['prompt'][:80]}"
            )
        return [TextContent(type="text", text="\n".join(lines))]

    if name == "snooze_task":
        try:
            text = snooze_task(
                str(arguments.get("key") or ""),
                str(arguments.get("until") or ""),
                str(arguments.get("note") or ""),
            )
        except ValueError as e:
            text = str(e)
        return [TextContent(type="text", text=text)]

    if name == "unsnooze_task":
        return [TextContent(
            type="text",
            text=unsnooze_task(str(arguments.get("key") or "")),
        )]

    if name == "list_task_snoozes":
        rows = list_snoozes()
        if not rows:
            return [TextContent(type="text", text="No snoozed tasks.")]
        lines = []
        for row in rows:
            state = "until" if row["active"] else "expired"
            title = row["title"] or row["page_id"]
            lines.append(f"{title} {state} {row['until']}")
        return [TextContent(type="text", text="\n".join(lines))]

    if name == "cancel_scheduled_task":
        tid = int(arguments["id"])
        ok = db.cancel(tid)
        return [TextContent(
            type="text",
            text=f"Cancelled task #{tid}." if ok else f"Task #{tid} not found or already done.",
        )]

    return [TextContent(type="text", text=f"Unknown tool: {name}")]


async def _request_bot_restart() -> list[TextContent]:
    """Trigger a deferred uri-assistant.service restart.

    Writes the request stamp `${BOT_DATA_DIR}/.restart_requested` (or asks a
    remote command to write it on the VM). The bot's `restart_watcher` task
    polls for that stamp, drains in-flight cursor-agent runs, then touches
    `.restart_apply` — that second stamp is what systemd's
    `uri-assistant-restart.path` watches, so the actual `systemctl restart`
    only happens once the bot is idle. This means calling the MCP mid-
    conversation no longer kills the run that requested it.

    Two modes, picked by env var:

    1. **Local** (default, no env var). Touches `.restart_requested` directly.
       Used by the on-VM bot when its own cursor-agent invokes the MCP.

    2. **Remote** (`SELF_MCP_RESTART_COMMAND` set). Runs the given shell
       command via `subprocess.run(..., shell=True)`. Used when this MCP
       runs on a non-VM host (e.g. the user's laptop in Cursor); the command is
       expected to SSH to the VM and touch the request stamp there. Without
       this, a local invocation would write a useless stamp on the laptop.

    The remote path is shell-evaluated so the user can wrap it in a script
    that handles SSH key forwarding, public-vs-private IP routing, etc.
    """
    remote_cmd = os.environ.get("SELF_MCP_RESTART_COMMAND", "").strip()
    if remote_cmd:
        try:
            proc = subprocess.run(
                remote_cmd,
                shell=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            return [TextContent(
                type="text",
                text=(
                    "Restart command timed out after 30s. "
                    f"Command: `{remote_cmd}`. "
                    "The stamp file may or may not have been touched on the VM; "
                    "check `systemctl status uri-assistant.service` to confirm."
                ),
            )]
        if proc.returncode == 0:
            return [TextContent(
                type="text",
                text=(
                    "Remote restart command succeeded. The bot's "
                    "restart_watcher will pick up the request stamp on its "
                    "next poll, drain any in-flight runs, and trigger systemd "
                    "to restart uri-assistant.service. Reply will land first. "
                    f"(stdout tail: `{(proc.stdout or '').strip()[-200:]}`)"
                ),
            )]
        return [TextContent(
            type="text",
            text=(
                f"Remote restart command FAILED (exit={proc.returncode}). "
                f"Command: `{remote_cmd}`. "
                f"stderr: `{(proc.stderr or '').strip()[:500]}`"
            ),
        )]

    data_dir = _data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    stamp = data_dir / ".restart_requested"
    stamp.write_text("restart\n", encoding="utf-8")
    return [TextContent(
        type="text",
        text=(
            f"Restart requested (touched `{stamp}`). The bot's "
            "restart_watcher polls for this stamp every couple of seconds, "
            "waits for all in-flight cursor-agent runs to finish, then writes "
            "`.restart_apply` to trigger the systemd restart. Your reply will "
            "be delivered to Slack/WhatsApp before the bot goes down. "
            "(If you're seeing this from a Cursor session on a laptop and the "
            "VM didn't restart, set SELF_MCP_RESTART_COMMAND in the local "
            "mcp.json to an SSH wrapper that touches the stamp on the VM.)"
        ),
    )]


async def _main() -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()
