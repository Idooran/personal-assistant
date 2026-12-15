"""Per-chat tool allowlist.

`WHATSAPP_TASKS_ONLY_GROUPS` lists WhatsApp chats whose turns run with
``BOT_TOOL_POLICY=tasks_only``. That policy is injected into the Antigravity
MCP subprocesses for that turn (not a process-global env write, so a private
chat running at the same time stays unrestricted).

Enforcement is in code:

- ``uri-assistant-self`` only exposes task tools (no ``schedule_task``).
- ``mcp-gateway`` refuses every server except ``notion-personal``, and only
  Tasks-database operations on that server.
- The Antigravity policy denies every builtin except ``finish`` and only
  allows the gateway calls the predicate accepts.

Prompt text is not the lock.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

TASKS_ONLY = "tasks_only"
POLICY_ENV = "BOT_TOOL_POLICY"
NOTION_SERVER = "notion-personal"

SELF_TASK_TOOLS = frozenset({
    "add_task",
    "list_tasks",
    "complete_task",
    "snooze_task",
    "unsnooze_task",
    "list_task_snoozes",
})

# Builtins the tasks-only turn may see. Everything else stays off, including
# shell, file read/write, web, and schedule.
TASKS_ONLY_BUILTIN_NAMES = ("finish",)

_PASSTHROUGH_ENV = (
    "NOTION_TASKS_DATABASE_ID",
    "NOTION_PERSONAL_TOKEN",
    "BOT_DATA_DIR",
    "TASKS_OWNERS",
    "TASKS_CATEGORIES",
    "TASKS_DONE_STATUSES",
    "TASKS_DONE_STATUS",
    "TASKS_OPEN_STATUS",
    "TASKS_DUE_DEFAULT_TIME",
    "TASKS_DUE_LOOKBACK_HOURS",
    "TASKS_PROP_TITLE",
    "TASKS_PROP_OWNER",
    "TASKS_PROP_CATEGORY",
    "TASKS_PROP_DUE",
    "TASKS_PROP_STATUS",
)

# Normalized tool-name fragments. Denied markers win.
_NOTION_DENY = ("search", "comment", "user", "delete", "block", "trash")
_NOTION_DB_READ = (
    "post-database-query",
    "query-a-data-source",
    "retrieve-a-database",
    "retrieve-a-data-source",
)
_NOTION_PAGE_CREATE = ("post-page",)
_NOTION_PAGE_EXISTING = ("patch-page", "retrieve-a-page")


@dataclass(frozen=True)
class Gate:
    allowed: bool
    reason: str = ""
    # When set, the page id still has to belong to the Tasks database.
    check_page_id: str = ""


def tasks_only_enabled() -> bool:
    return os.environ.get(POLICY_ENV, "").strip() == TASKS_ONLY


def tool_policy_for_chat(jid: str, tasks_only_groups) -> str | None:
    """Return the policy name for this chat, or None for an unrestricted chat."""
    if jid and jid in (tasks_only_groups or ()):
        return TASKS_ONLY
    return None


def overlay_mcp_env(env: dict | None, tool_policy: str | None) -> dict[str, str]:
    """Env for one MCP subprocess on this turn.

    Copies task configuration into the child when the parent has it. Sets
    ``BOT_TOOL_POLICY`` only for a tasks-only turn so other chats are unchanged.
    """
    out = {str(k): str(v) for k, v in (env or {}).items()}
    for key in _PASSTHROUGH_ENV:
        val = os.environ.get(key, "").strip()
        if val and not out.get(key, "").strip():
            out[key] = val
    if tool_policy == TASKS_ONLY:
        out[POLICY_ENV] = TASKS_ONLY
    else:
        out.pop(POLICY_ENV, None)
    return out


def filter_self_tool_names(names: list[str], *, policy: str | None) -> list[str]:
    if policy != TASKS_ONLY:
        return list(names)
    return [name for name in names if name in SELF_TASK_TOOLS]


def norm_notion_id(value: str) -> str:
    return re.sub(r"[^0-9a-f]", "", (value or "").lower())


def same_notion_id(left: str, right: str) -> bool:
    a, b = norm_notion_id(left), norm_notion_id(right)
    return len(a) >= 32 and a == b


def _norm_tool(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def _walk_strings(obj, keys: set[str], found: list[str]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in keys and isinstance(value, str):
                found.append(value)
            else:
                _walk_strings(value, keys, found)
    elif isinstance(obj, list):
        for item in obj:
            _walk_strings(item, keys, found)


def _database_ids(arguments: dict) -> list[str]:
    found: list[str] = []
    _walk_strings(arguments, {"database_id", "data_source_id"}, found)
    top = arguments.get("id")
    if isinstance(top, str):
        found.append(top)
    return found


def _page_id(arguments: dict) -> str:
    for key in ("page_id", "pageId"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    found: list[str] = []
    _walk_strings(arguments, {"page_id", "pageId"}, found)
    if found:
        return found[0]
    top = arguments.get("id")
    if isinstance(top, str):
        return top.strip()
    return ""


def _ids_match_database(ids: list[str], database_id: str) -> bool:
    if not ids:
        return False
    return all(same_notion_id(item, database_id) for item in ids)


def assess_gateway_request(
    server: str,
    tool: str,
    arguments: dict | None,
    *,
    policy: str | None,
    database_id: str,
) -> Gate:
    """Decide a gateway ``mcp_load`` / ``mcp_call`` before any child starts.

    ``tool`` is empty for ``mcp_load``. A non-tasks policy allows the call
    through (the gateway's normal behavior).
    """
    if policy != TASKS_ONLY:
        return Gate(True)
    server = (server or "").strip()
    if server != NOTION_SERVER:
        shown = server or "that server"
        return Gate(False, f"this chat cannot use {shown}")
    if not (tool or "").strip():
        return Gate(True)
    if not (database_id or "").strip():
        return Gate(False, "NOTION_TASKS_DATABASE_ID is not set")
    return _assess_notion_tool(tool, arguments or {}, database_id)


def _assess_notion_tool(tool: str, arguments: dict, database_id: str) -> Gate:
    name = _norm_tool(tool)
    if any(marker in name for marker in _NOTION_DENY):
        return Gate(False, "this chat cannot use that Notion operation")
    if not isinstance(arguments, dict):
        return Gate(False, "arguments must be an object")

    if any(marker in name for marker in _NOTION_DB_READ):
        ids = _database_ids(arguments)
        if not _ids_match_database(ids, database_id):
            return Gate(False, "that call is not limited to the Tasks database")
        return Gate(True)

    if any(marker in name for marker in _NOTION_PAGE_CREATE):
        ids = [
            item
            for item in _walk_db_ids_only(arguments)
        ]
        if not _ids_match_database(ids, database_id):
            return Gate(False, "new pages must be created in the Tasks database")
        return Gate(True)

    if any(marker in name for marker in _NOTION_PAGE_EXISTING):
        extra = _walk_db_ids_only(arguments)
        if extra and not _ids_match_database(extra, database_id):
            return Gate(False, "that call is not limited to the Tasks database")
        page_id = _page_id(arguments)
        if not page_id:
            return Gate(False, "a Tasks page id is required")
        return Gate(True, check_page_id=page_id)

    return Gate(False, "this chat cannot use that Notion operation")


def _walk_db_ids_only(arguments: dict) -> list[str]:
    found: list[str] = []
    _walk_strings(arguments, {"database_id", "data_source_id"}, found)
    return found


def filter_notion_tools(tools: list[dict], *, database_id: str) -> list[dict]:
    """Drop Notion tools a tasks-only chat must not see."""
    kept = []
    for tool in tools:
        name = str((tool or {}).get("name") or "")
        gate = _assess_notion_tool(name, {"database_id": database_id}, database_id)
        # Page tools need a page id, so the empty-args check would reject them.
        # Keep a tool when its name is an allowed Tasks operation.
        if _notion_tool_name_ok(name):
            kept.append(tool)
        elif gate.allowed:
            kept.append(tool)
    return kept


def _notion_tool_name_ok(tool: str) -> bool:
    name = _norm_tool(tool)
    if any(marker in name for marker in _NOTION_DENY):
        return False
    markers = _NOTION_DB_READ + _NOTION_PAGE_CREATE + _NOTION_PAGE_EXISTING
    return any(marker in name for marker in markers)


def _args_dict(args) -> dict | None:
    if isinstance(args, dict):
        return args
    if hasattr(args, "items"):
        try:
            return dict(args.items())
        except Exception:
            return None
    return None


def gateway_mcp_load_allowed(args) -> bool:
    """Antigravity ``when`` predicate for ``mcp_load`` on a tasks-only turn."""
    data = _args_dict(args)
    if data is None:
        return False
    return str(data.get("server") or "").strip() == NOTION_SERVER


def gateway_mcp_call_allowed(args, *, database_id: str | None = None) -> bool:
    """Antigravity ``when`` predicate for ``mcp_call`` on a tasks-only turn.

    Page reads and updates are allowed through to the gateway, which then
    checks the page's parent database. Every other server is refused here.
    """
    data = _args_dict(args)
    if data is None:
        return False
    raw = data.get("arguments") or {}
    if not isinstance(raw, dict):
        raw = {}
    db = (
        database_id
        if database_id is not None
        else os.environ.get("NOTION_TASKS_DATABASE_ID", "").strip()
    )
    gate = assess_gateway_request(
        str(data.get("server") or ""),
        str(data.get("tool") or ""),
        raw,
        policy=TASKS_ONLY,
        database_id=db or "",
    )
    return gate.allowed


def build_tasks_only_policy_rules(policy_api, servers) -> list:
    """SDK policy list: deny everything, then allow task tools only.

    ``policy_api`` is ``google.antigravity.hooks.policy`` (or a fake in tests).
    ``allow`` may return one rule or a list; both are flattened.
    """
    by_name = {getattr(server, "name", ""): server for server in servers}
    rules: list = []

    def add(item) -> None:
        # The SDK's allow(server, mcp_tools=...) returns a list of rules.
        # A single Policy (or a test tuple) is one rule.
        if isinstance(item, list):
            for part in item:
                add(part)
        else:
            rules.append(item)

    add(policy_api.deny_all())
    self_server = by_name.get("uri-assistant-self")
    if self_server is not None:
        add(policy_api.allow(
            self_server,
            mcp_tools=sorted(SELF_TASK_TOOLS),
            name="tasks_self",
        ))
    gateway = by_name.get("mcp-gateway")
    if gateway is not None:
        add(policy_api.allow(
            gateway,
            mcp_tools=["mcp_load"],
            when=gateway_mcp_load_allowed,
            name="tasks_gateway_load",
        ))
        add(policy_api.allow(
            gateway,
            mcp_tools=["mcp_call"],
            when=gateway_mcp_call_allowed,
            name="tasks_gateway_call",
        ))
    add(policy_api.allow("finish", name="tasks_finish"))
    return rules
