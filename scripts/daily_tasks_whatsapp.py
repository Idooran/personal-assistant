#!/usr/bin/env python3
"""Saturday 18:00 task digest for the family WhatsApp group.

Reads only NOTION_TASKS_DATABASE_ID. Drops done and snoozed rows, groups the
rest by category, and sends one message. No LLM. If the token cannot see the
database, exits quietly without searching the rest of the workspace.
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
    send_whatsapp,
    visible_tasks,
)
from bot.task_reminder import remember_digest, render_message  # noqa: E402

IL = ZoneInfo("Asia/Jerusalem")
log = logging.getLogger("daily_tasks_whatsapp")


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
    today = datetime.now(IL).date()
    visible, hidden = visible_tasks(tasks, cfg, today)
    shown = visible[:20]
    extra = len(visible) - len(shown)
    message = render_message(shown, hidden, today)
    if extra:
        message += f"\nועוד {extra}"
    if dry:
        log.info("dry-run tasks=%d snoozed=%d chars=%d", len(shown), hidden, len(message))
        return 0
    if not shown and hidden == 0:
        log.info("no open tasks; not sending")
        return 0
    jid = resolve_report_jid()
    if not jid:
        log.error("family group is not configured and the fallback name was not found")
        return 1
    if not send_whatsapp(jid, message):
        return 1
    remember_digest(shown, today)
    log.info("sent tasks=%d snoozed=%d", len(shown), hidden)
    return 0


if __name__ == "__main__":
    sys.exit(main())
