#!/usr/bin/env python3
"""Due-time reminders for the family WhatsApp group.

Polled on a short cron. Sends each open task once when its due moment has
arrived, and remembers the page id plus the due value so a later edit pings
again. Date-only values use TASKS_DUE_DEFAULT_TIME (default 09:00
Asia/Jerusalem). Snoozed tasks are skipped. Downtime is covered on the next
poll, up to TASKS_DUE_LOOKBACK_HOURS. No LLM and no cost line.
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path("/opt/assistant")
if str(ROOT) not in sys.path and ROOT.exists():
    sys.path.insert(0, str(ROOT))
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.notion_tasks import (  # noqa: E402
    NotionError,
    load_tasks_config,
    query_database,
    resolve_report_jid,
    select_due_reminders,
    send_whatsapp,
)
from bot.task_reminder import load_memory, remember_reminders, render_reminders  # noqa: E402

IL = ZoneInfo("Asia/Jerusalem")
log = logging.getLogger("task_due_whatsapp")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    dry = "--dry-run" in sys.argv
    cfg = load_tasks_config()
    token = os.environ.get("NOTION_PERSONAL_TOKEN", "").strip()
    if not cfg.database_id:
        log.error("NOTION_TASKS_DATABASE_ID is not set")
        return 1
    if not token:
        log.error("NOTION_PERSONAL_TOKEN is not set")
        return 1
    try:
        tasks = query_database(token, cfg)
    except NotionError as e:
        log.error("%s", e)
        return 1
    now = datetime.now(IL)
    due = select_due_reminders(tasks, load_memory(), now, cfg)
    if not due:
        log.info("no due reminders")
        return 0
    message = render_reminders(due)
    if dry:
        log.info("dry-run reminders=%d chars=%d", len(due), len(message))
        return 0
    jid = resolve_report_jid()
    if not jid:
        log.error("family group is not configured and the fallback name was not found")
        return 1
    if not send_whatsapp(jid, message):
        return 1
    remember_reminders(due, now)
    log.info("sent reminders=%d", len(due))
    return 0


if __name__ == "__main__":
    sys.exit(main())
