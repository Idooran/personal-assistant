---
description: Add, list, complete, and snooze shared family tasks in the Notion Tasks database. Use when someone asks to add a task, see the list, filter by category or owner, mark something done, or snooze a reminder.
---

# Shared tasks

The Tasks database is the only Notion surface for this. Its id is `NOTION_TASKS_DATABASE_ID`. Properties:

- **Task** — title
- **Owner** — select. Use a name from the `add_task` tool description (defaults include `אני` and `בת זוג`).
- **Category** — select. Defaults: `קניות`, `תינוק`, `אישי`, `בית`. More names can be added in env without a code change. Do not invent a category the tool rejects.
- **Due** — date, with or without a time (`YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SS`, Asia/Jerusalem). A date with no clock reminds at 09:00 unless `TASKS_DUE_DEFAULT_TIME` says otherwise.
- **Status** — open (`לביצוע` by default) or done (`הושלם` by default). Other done names are listed in `TASKS_DONE_STATUSES`.

## Tools

Prefer the self-MCP tools. They write only that database.

- `add_task` — title required. Optional owner, category, due, status.
- `list_tasks` — open tasks, grouped by category, with owner and due. Filter with `category` and/or `owner`. Snoozed rows are hidden.
- `complete_task` — number from the latest list, the title, or the page id.
- `snooze_task` / `unsnooze_task` / `list_task_snoozes` — a snooze hides the task from the Saturday 18:00 digest and from due reminders through `until` (that date inclusive). `until` is `YYYY-MM-DD`.

`notion-personal` may be used only for this same database (query, create, update, retrieve). Do not search the workspace, read other pages, or delete anything. In a tasks-only chat the gateway refuses every other server and every Notion call that is not this database. A page update is allowed only after the runtime checks the page belongs to the Tasks database.

## Reminders

The Saturday digest and due pings are scheduled scripts. They post to the family group by themselves. Do not also send them, and do not use `schedule_task` to duplicate them. Changing a task's due makes it eligible to ping again. Snoozing suppresses both.

## Tasks-only chats

Groups in `WHATSAPP_TASKS_ONLY_GROUPS` are locked in code, not only by this file. Shell, files, Gmail, calendar, Wolt, shopping, payments, and `schedule_task` are refused. If a tool returns an error, say so in one sentence and stop. Do not look for another way.

## Private chat

The owner's private group is not locked. Confirm before paying, sending email, messaging anyone outside the chat you are in, or deleting a Notion page. Posting the digest or a due reminder to the configured family group is a standing delivery, not a new message to someone else.
