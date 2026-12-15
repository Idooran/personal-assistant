"""Read and write the single shared Notion Tasks database.

Every query uses ``NOTION_TASKS_DATABASE_ID``. There is no workspace search
and no to-do block scan. The Saturday digest and the due-reminder script are
deterministic: they never call Gemini.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .task_reminder import (
    Task,
    is_snoozed,
    load_memory,
    remember_list,
    render_message,
)

log = logging.getLogger("notion_tasks")

IL = ZoneInfo("Asia/Jerusalem")
_NOTION = "https://api.notion.com/v1"
_VERSION = "2022-06-28"

DEFAULT_CATEGORIES = "קניות,תינוק,אישי,בית"
DEFAULT_OWNERS = "אני,בת זוג"
DEFAULT_DONE = "הושלם,בוצע,סגור,Done,done,completed,complete,closed"
DEFAULT_DONE_WRITE = "הושלם"
DEFAULT_OPEN = "לביצוע"
DEFAULT_DUE_TIME = "09:00"
DEFAULT_LOOKBACK_HOURS = 168
DEFAULT_GROUP_NAME = "עוזר אישי"


class NotionError(RuntimeError):
    pass


@dataclass(frozen=True)
class TasksConfig:
    database_id: str
    owners: tuple[str, ...]
    categories: tuple[str, ...]
    done_names: frozenset[str]
    done_write: str
    open_status: str
    default_due_time: str
    lookback_hours: int
    title_prop: str = "Task"
    owner_prop: str = "Owner"
    category_prop: str = "Category"
    due_prop: str = "Due"
    status_prop: str = "Status"


def _csv(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in (raw or "").split(",") if part.strip())


def load_tasks_config() -> TasksConfig:
    try:
        lookback = int(os.environ.get("TASKS_DUE_LOOKBACK_HOURS", str(DEFAULT_LOOKBACK_HOURS)))
    except ValueError:
        lookback = DEFAULT_LOOKBACK_HOURS
    due_time = os.environ.get("TASKS_DUE_DEFAULT_TIME", DEFAULT_DUE_TIME).strip() or DEFAULT_DUE_TIME
    if not re.fullmatch(r"\d{1,2}:\d{2}", due_time):
        due_time = DEFAULT_DUE_TIME
    return TasksConfig(
        database_id=os.environ.get("NOTION_TASKS_DATABASE_ID", "").strip(),
        owners=_csv(os.environ.get("TASKS_OWNERS", DEFAULT_OWNERS)),
        categories=_csv(os.environ.get("TASKS_CATEGORIES", DEFAULT_CATEGORIES)),
        done_names=frozenset(
            name.casefold()
            for name in _csv(os.environ.get("TASKS_DONE_STATUSES", DEFAULT_DONE))
        ),
        done_write=os.environ.get("TASKS_DONE_STATUS", DEFAULT_DONE_WRITE).strip() or DEFAULT_DONE_WRITE,
        open_status=os.environ.get("TASKS_OPEN_STATUS", DEFAULT_OPEN).strip() or DEFAULT_OPEN,
        default_due_time=due_time,
        lookback_hours=max(0, lookback),
        title_prop=os.environ.get("TASKS_PROP_TITLE", "Task").strip() or "Task",
        owner_prop=os.environ.get("TASKS_PROP_OWNER", "Owner").strip() or "Owner",
        category_prop=os.environ.get("TASKS_PROP_CATEGORY", "Category").strip() or "Category",
        due_prop=os.environ.get("TASKS_PROP_DUE", "Due").strip() or "Due",
        status_prop=os.environ.get("TASKS_PROP_STATUS", "Status").strip() or "Status",
    )


def notion_request(token: str, method: str, path: str, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        _NOTION + path,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": _VERSION,
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        log.error("notion http %s", e.code)
        raise NotionError(f"notion http {e.code}") from e
    except urllib.error.URLError as e:
        log.error("notion network %s", type(getattr(e, "reason", None)).__name__)
        raise NotionError("notion network error") from e


def _plain(rich: list | None) -> str:
    return "".join((part or {}).get("plain_text") or "" for part in rich or []).strip()


def _prop_text(val: dict | None) -> str:
    if not isinstance(val, dict):
        return ""
    kind = val.get("type")
    if kind == "title":
        return _plain(val.get("title"))
    if kind == "rich_text":
        return _plain(val.get("rich_text"))
    if kind == "select":
        return str(((val.get("select") or {}) or {}).get("name") or "")
    if kind == "status":
        return str(((val.get("status") or {}) or {}).get("name") or "")
    if kind == "date":
        return str(((val.get("date") or {}) or {}).get("start") or "")
    if kind == "checkbox":
        return "done" if val.get("checkbox") else ""
    return ""


def is_done_status(status: str, done_names: frozenset[str]) -> bool:
    return (status or "").strip().casefold() in done_names


def task_from_page(page: dict, cfg: TasksConfig) -> Task | None:
    if not isinstance(page, dict):
        return None
    if page.get("archived") or page.get("in_trash"):
        return None
    props = page.get("properties") or {}
    title = _prop_text(props.get(cfg.title_prop))
    page_id = str(page.get("id") or "").strip()
    if not title or not page_id:
        return None
    due_raw = _prop_text(props.get(cfg.due_prop))
    status_val = props.get(cfg.status_prop) or {}
    status = _prop_text(status_val)
    if isinstance(status_val, dict) and status_val.get("type") == "checkbox" and status_val.get("checkbox"):
        status = cfg.done_write
    return Task(
        page_id=page_id,
        title=title,
        due=due_raw[:10] if due_raw else None,
        edited=str(page.get("last_edited_time") or ""),
        url=str(page.get("url") or ""),
        owner=_prop_text(props.get(cfg.owner_prop)),
        category=_prop_text(props.get(cfg.category_prop)),
        status=status,
        due_raw=due_raw,
    )


def query_database(token: str, cfg: TasksConfig) -> list[Task]:
    """Every row in the configured Tasks database. No other Notion call."""
    if not cfg.database_id:
        raise NotionError("NOTION_TASKS_DATABASE_ID is not set")
    if not token:
        raise NotionError("NOTION_PERSONAL_TOKEN is not set")
    rows: list[dict] = []
    cursor = None
    for _ in range(10):
        body: dict = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        data = notion_request(token, "POST", f"/databases/{cfg.database_id}/query", body)
        rows.extend(data.get("results") or [])
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    found: dict[str, Task] = {}
    for row in rows:
        task = task_from_page(row, cfg)
        if task:
            found[task.page_id] = task
    return sorted(found.values(), key=lambda t: (t.due_raw or t.due or "9999-99-99", t.title))


def open_tasks(tasks: list[Task], cfg: TasksConfig) -> list[Task]:
    return [task for task in tasks if not is_done_status(task.status, cfg.done_names)]


def visible_tasks(
    tasks: list[Task],
    cfg: TasksConfig,
    today: date | None = None,
    path=None,
) -> tuple[list[Task], int]:
    """Open tasks with snoozed ones removed. Returns (visible, snoozed_count)."""
    today = today or datetime.now(IL).date()
    memory = load_memory(path)
    snoozed_ids = {
        page_id
        for page_id, entry in (memory.get("snoozes") or {}).items()
        if is_snoozed(entry, today)
    }
    opened = open_tasks(tasks, cfg)
    visible = [task for task in opened if task.page_id not in snoozed_ids]
    return visible, len(opened) - len(visible)


def database_schema(token: str, cfg: TasksConfig) -> dict[str, str]:
    data = notion_request(token, "GET", f"/databases/{cfg.database_id}")
    out: dict[str, str] = {}
    for name, val in (data.get("properties") or {}).items():
        if isinstance(val, dict) and val.get("type"):
            out[str(name)] = str(val["type"])
    return out


def _write_value(ptype: str, value: str) -> dict:
    if ptype == "title":
        return {"title": [{"text": {"content": value}}]}
    if ptype == "rich_text":
        return {"rich_text": [{"text": {"content": value}}]}
    if ptype == "select":
        return {"select": {"name": value}}
    if ptype == "status":
        return {"status": {"name": value}}
    if ptype == "multi_select":
        return {"multi_select": [{"name": value}]}
    if ptype == "date":
        return {"date": {"start": value}}
    if ptype == "checkbox":
        return {"checkbox": value.strip().casefold() in {"1", "true", "yes", "done", "הושלם"}}
    raise NotionError(f"cannot write Notion type {ptype}")


def _canon(value: str, allowed: tuple[str, ...]) -> str:
    folded = {item.casefold(): item for item in allowed}
    return folded.get(value.strip().casefold(), value.strip())


def _check_option(label: str, value: str, allowed: tuple[str, ...]) -> str | None:
    """None when the value is empty, the allow-list is empty, or it matches."""
    if not value or not allowed:
        return None
    if value.casefold() in {item.casefold() for item in allowed}:
        return None
    return f"{label} לא ברשימה. אפשרויות: {', '.join(allowed)}"


def add_task(
    *,
    title: str,
    owner: str = "",
    category: str = "",
    due: str = "",
    status: str = "",
    token: str | None = None,
    cfg: TasksConfig | None = None,
) -> str:
    cfg = cfg or load_tasks_config()
    token = (token if token is not None else os.environ.get("NOTION_PERSONAL_TOKEN", "")).strip()
    title = (title or "").strip()
    if not title:
        return "חסרה כותרת."
    if not cfg.database_id:
        return "NOTION_TASKS_DATABASE_ID is not set"
    if not token:
        return "NOTION_PERSONAL_TOKEN is not set"
    owner_err = _check_option("בעלים", owner.strip(), cfg.owners)
    if owner_err and owner.strip():
        return owner_err
    cat_err = _check_option("קטגוריה", category.strip(), cfg.categories)
    if cat_err and category.strip():
        return cat_err
    due = (due or "").strip()
    if due and due_moment(due, cfg.default_due_time) is None:
        return "תאריך לא תקין. השתמשו ב-YYYY-MM-DD או YYYY-MM-DDTHH:MM:SS."
    try:
        schema = database_schema(token, cfg)
        props: dict = {}
        props[cfg.title_prop] = _write_value(schema.get(cfg.title_prop, "title"), title)
        if owner.strip():
            props[cfg.owner_prop] = _write_value(
                schema.get(cfg.owner_prop, "select"), _canon(owner, cfg.owners)
            )
        if category.strip():
            props[cfg.category_prop] = _write_value(
                schema.get(cfg.category_prop, "select"), _canon(category, cfg.categories)
            )
        if due:
            props[cfg.due_prop] = _write_value(schema.get(cfg.due_prop, "date"), due)
        status_name = (status or cfg.open_status).strip()
        if status_name and cfg.status_prop in schema:
            props[cfg.status_prop] = _write_value(schema[cfg.status_prop], status_name)
        notion_request(token, "POST", "/pages", {
            "parent": {"database_id": cfg.database_id},
            "properties": props,
        })
    except NotionError as e:
        return str(e)
    bits = [f"הוספתי «{title}»"]
    if category.strip():
        bits.append(category.strip())
    if owner.strip():
        bits.append(owner.strip())
    if due:
        bits.append(due)
    return " — ".join(bits)


def list_tasks_text(
    *,
    category: str = "",
    owner: str = "",
    include_done: bool = False,
    token: str | None = None,
    cfg: TasksConfig | None = None,
) -> str:
    cfg = cfg or load_tasks_config()
    token = (token if token is not None else os.environ.get("NOTION_PERSONAL_TOKEN", "")).strip()
    try:
        tasks = query_database(token, cfg)
    except NotionError as e:
        return str(e)
    if not include_done:
        tasks = open_tasks(tasks, cfg)
    if category.strip():
        want = category.strip().casefold()
        tasks = [task for task in tasks if task.category.casefold() == want]
    if owner.strip():
        want = owner.strip().casefold()
        tasks = [task for task in tasks if task.owner.casefold() == want]
    today = datetime.now(IL).date()
    memory = load_memory()
    snoozed_ids = {
        page_id
        for page_id, entry in (memory.get("snoozes") or {}).items()
        if is_snoozed(entry, today)
    }
    hidden = len([task for task in tasks if task.page_id in snoozed_ids])
    shown = [task for task in tasks if task.page_id not in snoozed_ids]
    remember_list(shown, today)
    return render_message(shown, hidden, today)


def complete_task(
    key: str,
    *,
    token: str | None = None,
    cfg: TasksConfig | None = None,
) -> str:
    cfg = cfg or load_tasks_config()
    token = (token if token is not None else os.environ.get("NOTION_PERSONAL_TOKEN", "")).strip()
    if not cfg.database_id:
        return "NOTION_TASKS_DATABASE_ID is not set"
    if not token:
        return "NOTION_PERSONAL_TOKEN is not set"
    try:
        tasks = open_tasks(query_database(token, cfg), cfg)
    except NotionError as e:
        return str(e)
    page_id = _resolve_open_task(key, tasks)
    if not page_id:
        return f"לא מצאתי משימה פתוחה עבור {key!r}."
    title = next((task.title for task in tasks if task.page_id == page_id), page_id)
    try:
        schema = database_schema(token, cfg)
        ptype = schema.get(cfg.status_prop)
        if not ptype:
            return f"אין מאפיין {cfg.status_prop} במסד."
        value = "true" if ptype == "checkbox" else cfg.done_write
        notion_request(token, "PATCH", f"/pages/{page_id}", {
            "properties": {cfg.status_prop: _write_value(ptype, value)},
        })
    except NotionError as e:
        return str(e)
    return f"סימנתי את «{title}» כ{cfg.done_write}."


def _resolve_open_task(key: str, tasks: list[Task]) -> str | None:
    from .task_reminder import resolve_task_key

    raw = (key or "").strip()
    if not raw:
        return None
    by_id = {task.page_id: task for task in tasks}
    folded = {task.title.casefold(): task.page_id for task in tasks}
    if raw in by_id:
        return raw
    norm = re.sub(r"[^0-9a-f]", "", raw.lower())
    if len(norm) >= 32:
        for page_id in by_id:
            if re.sub(r"[^0-9a-f]", "", page_id.lower()) == norm:
                return page_id
    if raw.casefold() in folded:
        return folded[raw.casefold()]
    hits = [
        task.page_id
        for task in tasks
        if raw.casefold() in task.title.casefold() or task.title.casefold() in raw.casefold()
    ]
    if len(hits) == 1:
        return hits[0]
    memory_id = resolve_task_key(raw, load_memory())
    if memory_id and memory_id in by_id:
        return memory_id
    if memory_id:
        norm_mem = re.sub(r"[^0-9a-f]", "", memory_id.lower())
        for page_id in by_id:
            if re.sub(r"[^0-9a-f]", "", page_id.lower()) == norm_mem:
                return page_id
    return None


def due_moment(raw: str, default_hhmm: str, now_tz: ZoneInfo = IL) -> datetime | None:
    """Date-only values fire at ``default_hhmm`` Asia/Jerusalem. Naive datetimes
    are Asia/Jerusalem. Offsets are converted."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        hh_s, mm_s = (default_hhmm or DEFAULT_DUE_TIME).split(":", 1)
        hh, mm = int(hh_s), int(mm_s)
    except ValueError:
        hh, mm = 9, 0
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        day = date.fromisoformat(text)
        return datetime(day.year, day.month, day.day, hh, mm, tzinfo=now_tz)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=now_tz)
    return parsed.astimezone(now_tz)


def needs_reminder(task: Task, memory: dict, now: datetime, cfg: TasksConfig) -> bool:
    raw = task.due_raw or ""
    if not raw or is_done_status(task.status, cfg.done_names):
        return False
    entry = (memory.get("snoozes") or {}).get(task.page_id)
    if entry and is_snoozed(entry, now.astimezone(IL).date()):
        return False
    moment = due_moment(raw, cfg.default_due_time)
    if moment is None or moment > now:
        return False
    if cfg.lookback_hours >= 0 and now - moment > timedelta(hours=cfg.lookback_hours):
        return False
    prev = (memory.get("reminders") or {}).get(task.page_id) or {}
    if str(prev.get("due") or "") == raw:
        return False
    return True


def select_due_reminders(
    tasks: list[Task],
    memory: dict,
    now: datetime,
    cfg: TasksConfig,
) -> list[Task]:
    return [task for task in tasks if needs_reminder(task, memory, now, cfg)]


def page_in_tasks_database(page_id: str, database_id: str, token: str | None = None) -> bool:
    """True only when the page's parent is the Tasks database. Fail closed."""
    token = (token if token is not None else os.environ.get("NOTION_PERSONAL_TOKEN", "")).strip()
    if not token or not page_id or not database_id:
        return False
    try:
        page = notion_request(token, "GET", f"/pages/{page_id}")
    except NotionError:
        return False
    parent = page.get("parent") or {}
    parent_id = str(parent.get("database_id") or parent.get("data_source_id") or "")
    from .tool_policy import same_notion_id

    return same_notion_id(parent_id, database_id)


def lookup_group_by_name(name: str) -> str | None:
    db = os.environ.get(
        "WHATSAPP_MESSAGES_DB",
        "/home/assistant/tools/whatsapp-mcp/whatsapp-bridge/store/messages.db",
    )
    if not name or not os.path.exists(db):
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        rows = con.execute(
            "SELECT jid FROM chats WHERE jid LIKE '%@g.us' AND name = ? "
            "ORDER BY last_message_time DESC",
            (name,),
        ).fetchall()
    except sqlite3.Error as e:
        log.info("group lookup failed: %s", type(e).__name__)
        return None
    return rows[0][0] if rows else None


def resolve_report_jid() -> str | None:
    """Family-group destination. ``TASKS_FAMILY_GROUP_JID`` wins. If it is
    unset, look up ``TASKS_FAMILY_GROUP_NAME`` (default ``עוזר אישי``)."""
    jid = os.environ.get("TASKS_FAMILY_GROUP_JID", "").strip()
    if jid:
        return jid
    name = os.environ.get("TASKS_FAMILY_GROUP_NAME", DEFAULT_GROUP_NAME).strip() or DEFAULT_GROUP_NAME
    return lookup_group_by_name(name)


# Same prefix as bot.whatsapp_listener.BOT_REPLY_TAG. Outgoing bridge rows are
# is_from_me=1, and the digest text contains the wake word, so an untagged
# send would wake the bot on its own reminder.
_BOT_TAG = "עוזר אישי:"


def send_whatsapp(jid: str, message: str) -> bool:
    text = message if message.startswith(_BOT_TAG) else f"{_BOT_TAG} {message}"
    base = os.environ.get("WHATSAPP_BRIDGE_URL", "http://127.0.0.1:8080/api").rstrip("/")
    req = urllib.request.Request(
        base + "/send",
        data=json.dumps({"recipient": jid, "message": text}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status < 400
    except urllib.error.HTTPError as e:
        log.error("whatsapp send failed %s", e.code)
        return False
    except urllib.error.URLError as e:
        log.error("whatsapp network %s", type(getattr(e, "reason", None)).__name__)
        return False
