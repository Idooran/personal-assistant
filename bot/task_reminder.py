"""Saturday personal-Notion task note, with snooze memory.

The note goes to the shared WhatsApp group (the user and household) on Saturday at
18:00 Asia/Jerusalem. It lists open tasks, then suggests a concrete action
only where the assistant can actually do one. Physical chores stay on the
list with no offer. Snoozes live in ``<BOT_DATA_DIR>/task_memory.json`` so
a later "תדחה את זה" survives a new agent session. A snooze hides the task
through ``until`` (that date inclusive). The next Saturday note brings it back.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

IL = ZoneInfo("Asia/Jerusalem")

_DONE = {
    "done",
    "complete",
    "completed",
    "closed",
    "סגור",
    "הושלם",
    "בוצע",
    "גמור",
}
_DONE_KEYS = ("status", "done", "complete", "סטטוס", "הושלם", "בוצע")
# Concrete actions only. Anything that does not match (cleaning, painting,
# moving things, the car, the garden) is listed and not offered.
_HELP = (
    (("שגרירות", "דרכון", "פורטוגל", "ויזה"), "לתפוס תור בשגרירות ולסדר את הדרכון."),
    (("שופרסל", "סודה"), "להזמין סודה מסופרסל, קבוע כל שבועיים."),
    (("מכבי", "מרשם", "תרופה", "כדור", "קופת חולים"), "לקבוע תור במכבי ולחדש כדורים."),
    (("רופא", "doctor"), "לקבוע תור."),
    (("מיטב", "מניות", "טופס"), "למלא את הטופס."),
    (("מייל", "אימייל", "email", "gmail"), "לנסח את המייל."),
    (("יומן", "פגישה", "calendar", "meeting"), "לבדוק יומן ולמצוא זמן."),
    (("טיסה", "מלון", "airbnb", "flight", "hotel", "חופשה"), "לחפש טיסות ומלון."),
    (("מסעדה", "restaurant", "ontopo", "שולחן"), "לחפש שולחן."),
    (("תשלום", "חשבון", "חיוב", "invoice"), "לבדוק אם זה ירד בכרטיס."),
    (("אייפון", "יד2"), "לנסח מודעת מכירה."),
)


@dataclass
class Task:
    page_id: str
    title: str
    due: str | None = None
    edited: str = ""
    url: str = ""
    owner: str = ""
    category: str = ""
    status: str = ""
    # Notion `start` exactly as stored, including a clock time when there is one.
    # Reminder identity uses this so a re-dated task pings again.
    due_raw: str = ""


def memory_path() -> Path:
    data = Path(os.environ.get("BOT_DATA_DIR", "bot/data"))
    if not data.is_absolute():
        data = Path(__file__).resolve().parent.parent / data
    return data / "task_memory.json"


def load_memory(path: Path | None = None) -> dict:
    path = path or memory_path()
    if not path.exists():
        return {"snoozes": {}, "last_digest": {"date": "", "items": []}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"snoozes": {}, "last_digest": {"date": "", "items": []}}
    data.setdefault("snoozes", {})
    data.setdefault("last_digest", {"date": "", "items": []})
    return data


def save_memory(data: dict, path: Path | None = None) -> None:
    path = path or memory_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _today() -> date:
    return datetime.now(IL).date()


def _parse_until(until: str) -> str:
    raw = (until or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise ValueError("until must be YYYY-MM-DD")
    date.fromisoformat(raw)
    return raw


def is_snoozed(entry: dict, today: date | None = None) -> bool:
    today = today or _today()
    until = str((entry or {}).get("until") or "")
    try:
        return date.fromisoformat(until) >= today
    except ValueError:
        return False


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).casefold()


def _list_blocks(data: dict) -> list[dict]:
    blocks = []
    for key in ("last_list", "last_digest"):
        block = data.get(key) or {}
        if isinstance(block, dict) and block.get("items"):
            blocks.append(block)
    return blocks


def _newest_items(data: dict) -> list:
    """Numbers refer to the most recent list the chat saw (a list_tasks
    reply, or the Saturday digest if that was later)."""
    blocks = _list_blocks(data)
    if not blocks:
        return []

    def stamp(block: dict) -> str:
        return str(block.get("at") or block.get("date") or "")

    blocks.sort(key=stamp)
    return list(blocks[-1].get("items") or [])


def _all_listed_items(data: dict) -> list:
    items: list = []
    for block in _list_blocks(data):
        items.extend(block.get("items") or [])
    return items


def resolve_task_key(key: str, data: dict) -> str | None:
    """Map a number, title, or page id from the latest list to a page id."""
    raw = (key or "").strip()
    if not raw:
        return None
    items = _newest_items(data)
    titled = _all_listed_items(data)
    snoozes = data.get("snoozes") or {}
    if raw in snoozes:
        return raw
    if raw.isdigit():
        n = int(raw)
        for item in items:
            if int(item.get("n") or 0) == n and item.get("page_id"):
                return str(item["page_id"])
        return None
    folded = _norm(raw)
    for item in titled:
        if str(item.get("page_id") or "") == raw:
            return raw
    hits = []
    for item in titled:
        title = _norm(str(item.get("title") or ""))
        if title and (folded == title or folded in title or title in folded):
            hits.append(str(item.get("page_id") or ""))
    hits = [h for h in hits if h]
    if len(hits) == 1:
        return hits[0]
    if re.fullmatch(r"[0-9a-fA-F-]{32,}", raw):
        return raw
    return None


def snooze_task(key: str, until: str, note: str = "", path: Path | None = None) -> str:
    path = path or memory_path()
    data = load_memory(path)
    page_id = resolve_task_key(key, data)
    if not page_id:
        return f"לא מצאתי משימה בשם {key!r}. תנו מספר מהרשימה האחרונה, או את הכותרת."
    day = _parse_until(until)
    title = ""
    for item in _all_listed_items(data):
        if str(item.get("page_id")) == page_id:
            title = str(item.get("title") or "")
            break
    data.setdefault("snoozes", {})[page_id] = {
        "until": day,
        "title": title,
        "note": (note or "").strip(),
    }
    save_memory(data, path)
    shown = title or page_id
    return f"דחיתי את «{shown}» עד {day} כולל. היא תחזור למחרת."


def unsnooze_task(key: str, path: Path | None = None) -> str:
    path = path or memory_path()
    data = load_memory(path)
    page_id = resolve_task_key(key, data)
    snoozes = data.get("snoozes") or {}
    if not page_id or page_id not in snoozes:
        return f"אין דחייה פעילה עבור {key!r}."
    title = str((snoozes.pop(page_id) or {}).get("title") or page_id)
    data["snoozes"] = snoozes
    save_memory(data, path)
    return f"החזרתי את «{title}» לתזכורת."


def list_snoozes(path: Path | None = None, today: date | None = None) -> list[dict]:
    today = today or _today()
    data = load_memory(path)
    rows = []
    for page_id, entry in (data.get("snoozes") or {}).items():
        rows.append({
            "page_id": page_id,
            "title": (entry or {}).get("title") or "",
            "until": (entry or {}).get("until") or "",
            "active": is_snoozed(entry or {}, today),
            "note": (entry or {}).get("note") or "",
        })
    rows.sort(key=lambda r: (not r["active"], r["until"], r["title"]))
    return rows


def _plain(rich: list | None) -> str:
    return "".join((part or {}).get("plain_text") or "" for part in rich or []).strip()


def page_title(page: dict) -> str:
    props = page.get("properties") or {}
    for val in props.values():
        if (val or {}).get("type") == "title":
            title = _plain((val or {}).get("title"))
            if title:
                return title
    return _plain(page.get("title"))


def _done_label(label: str) -> bool:
    return (label or "").strip().casefold() in _DONE


def is_completed(page: dict) -> bool:
    if page.get("archived") or page.get("in_trash"):
        return True
    for name, val in (page.get("properties") or {}).items():
        if not isinstance(val, dict):
            continue
        lname = str(name).casefold()
        if not any(key in lname for key in _DONE_KEYS):
            continue
        kind = val.get("type")
        if kind == "checkbox":
            return bool(val.get("checkbox"))
        if kind == "status":
            return _done_label(((val.get("status") or {}) or {}).get("name") or "")
        if kind == "select":
            return _done_label(((val.get("select") or {}) or {}).get("name") or "")
    return False


def _due(page: dict) -> str | None:
    for val in (page.get("properties") or {}).values():
        if not isinstance(val, dict) or val.get("type") != "date":
            continue
        start = ((val.get("date") or {}) or {}).get("start") or ""
        if start:
            return str(start)[:10]
    return None


def is_task_page(page: dict) -> bool:
    """A database row, or a page with a status, checkbox, or date."""
    parent = page.get("parent") or {}
    if parent.get("type") in {"database_id", "data_source_id"}:
        return True
    for val in (page.get("properties") or {}).values():
        if isinstance(val, dict) and val.get("type") in {"status", "checkbox", "date"}:
            return True
    return False


def tasks_from_blocks(blocks: list[dict]) -> list[Task]:
    """Unchecked to-do blocks on a Notion page. Checked ones are done."""
    found: list[Task] = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "to_do":
            continue
        body = block.get("to_do") or {}
        if body.get("checked"):
            continue
        title = _plain(body.get("rich_text")).strip()
        block_id = str(block.get("id") or "").strip()
        if title and block_id:
            found.append(Task(page_id=block_id, title=title))
    return found


def tasks_from_pages(pages: list[dict]) -> list[Task]:
    found: dict[str, Task] = {}
    for page in pages:
        if not isinstance(page, dict):
            continue
        if page.get("object") not in (None, "page"):
            continue
        if not is_task_page(page):
            continue
        if is_completed(page):
            continue
        title = page_title(page)
        page_id = str(page.get("id") or "").strip()
        if not title or not page_id:
            continue
        found[page_id] = Task(
            page_id=page_id,
            title=title,
            due=_due(page),
            edited=str(page.get("last_edited_time") or ""),
            url=str(page.get("url") or ""),
        )
    return sorted(found.values(), key=lambda t: (t.due or "9999-99-99", t.title))


def propose(title: str) -> str:
    """A specific action the assistant can take, or empty for a physical chore."""
    folded = title.casefold()
    for keys, line in _HELP:
        if any(key.casefold() in folded for key in keys):
            return line
    return ""


def format_due(raw: str | None) -> str:
    """`2026-12-20` → `20/12`. A clock time is kept: `20/12 14:30`."""
    text = (raw or "").strip()
    if len(text) < 10:
        return ""
    try:
        year_s, month_s, day_s = text[:10].split("-")
        day, month = int(day_s), int(month_s)
        int(year_s)
    except ValueError:
        return text
    clock = ""
    if "T" in text[10:]:
        hhmm = text.split("T", 1)[1][:5]
        if re.fullmatch(r"\d{2}:\d{2}", hhmm):
            clock = f" {hhmm}"
    return f"{day}/{month}{clock}"


def _category_order() -> list[str]:
    raw = os.environ.get("TASKS_CATEGORIES", "קניות,תינוק,אישי,בית")
    return [part.strip() for part in raw.split(",") if part.strip()]


def group_tasks(tasks: list[Task]) -> list[tuple[str, list[Task]]]:
    """Known categories first (env order), then any other names, then uncategorized."""
    order = _category_order()
    buckets: dict[str, list[Task]] = {}
    for task in tasks:
        buckets.setdefault(task.category or "", []).append(task)
    for items in buckets.values():
        items.sort(key=lambda t: ((t.due_raw or t.due or "9999-99-99"), t.title))

    def rank(name: str) -> tuple:
        if not name:
            return (2, "")
        try:
            return (0, order.index(name))
        except ValueError:
            return (1, name.casefold())

    labels = sorted(buckets, key=rank)
    return [(name or "בלי קטגוריה", buckets[name]) for name in labels]


def _task_line(n: int, task: Task) -> str:
    bits = [f"{n}. {task.title}"]
    if task.owner:
        bits.append(task.owner)
    due = format_due(task.due_raw or task.due or "")
    if due:
        bits.append(due)
    return " — ".join(bits)


def render_message(tasks: list[Task], snoozed: int, today: date | None = None) -> str:
    today = today or _today()
    lines = [f"משימות פתוחות ({today.day}/{today.month})"]
    if not tasks:
        lines.append("אין משימות פתוחות.")
    else:
        n = 0
        for label, items in group_tasks(tasks):
            lines.append("")
            lines.append(f"*{label}*")
            for task in items:
                n += 1
                lines.append(_task_line(n, task))
    if snoozed:
        lines.append(f"בדחייה: {snoozed}")
    lines.append("לדחות: עוזרי תדחה את 1 עד YYYY-MM-DD")
    return "\n".join(lines)


def render_reminders(tasks: list[Task]) -> str:
    lines = ["תזכורת"]
    for task in tasks:
        bits = [task.title]
        if task.owner:
            bits.append(task.owner)
        if task.category:
            bits.append(task.category)
        due = format_due(task.due_raw or task.due or "")
        if due:
            bits.append(due)
        lines.append(" — ".join(bits))
    return "\n".join(lines)


def _stamp_items(tasks: list[Task], today: date) -> dict:
    return {
        "at": datetime.now(IL).isoformat(timespec="seconds"),
        "date": today.isoformat(),
        "items": [
            {"n": i, "page_id": task.page_id, "title": task.title}
            for i, task in enumerate(tasks, 1)
        ],
    }


def remember_digest(tasks: list[Task], today: date | None = None, path: Path | None = None) -> None:
    path = path or memory_path()
    data = load_memory(path)
    today = today or _today()
    data["last_digest"] = _stamp_items(tasks, today)
    save_memory(data, path)


def remember_list(tasks: list[Task], today: date | None = None, path: Path | None = None) -> None:
    path = path or memory_path()
    data = load_memory(path)
    today = today or _today()
    data["last_list"] = _stamp_items(tasks, today)
    save_memory(data, path)


def remember_reminders(tasks: list[Task], now: datetime | None = None, path: Path | None = None) -> None:
    path = path or memory_path()
    data = load_memory(path)
    now = now or datetime.now(IL)
    data.setdefault("reminders", {})
    for task in tasks:
        data["reminders"][task.page_id] = {
            "due": task.due_raw or task.due or "",
            "sent": now.isoformat(timespec="seconds"),
        }
    save_memory(data, path)
