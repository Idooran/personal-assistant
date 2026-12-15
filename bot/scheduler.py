"""APScheduler layer.

Polls the `scheduled_tasks` table for pending rows written by the self-MCP,
registers APScheduler jobs, and on fire invokes cursor-agent and posts the
result as a new top-level message in #uri-assistant using the bot's
AsyncWebClient.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from .agent_runner import AgentRunError, run_agent
from .config import Config
from .db import DB

log = logging.getLogger(__name__)


async def run_scheduler_loop(
    cfg: Config, db: DB, client: AsyncWebClient | None = None
) -> None:
    """Drive scheduled tasks. `client` is the Slack web client used for Slack
    delivery + the triage refresh; it's optional so the Slack-less personal box
    (bot.whatsapp_only) can run the scheduler purely for WhatsApp-targeted
    tasks (those carry a target_chat_jid and deliver via the bridge)."""
    scheduler = AsyncIOScheduler(timezone="Asia/Jerusalem")
    scheduler.start()
    log.info("scheduler started (slack=%s)", "yes" if client else "no")

    if client is not None:
        _register_slack_triage(scheduler, client)

    try:
        while True:
            try:
                _sync_jobs(cfg, db, client, scheduler)
            except Exception as e:
                log.exception("scheduler poll failed: %s", e)
            await asyncio.sleep(5.0)
    finally:
        scheduler.shutdown(wait=False)


def _register_slack_triage(scheduler: AsyncIOScheduler, client: AsyncWebClient) -> None:
    """Schedule the Slack triage canvas refresh.

    Controlled by ``SLACK_TRIAGE_INTERVAL_MIN`` (default 15; set to 0 to
    disable). Kicks off once a minute after startup to populate the canvas,
    then every N minutes thereafter.
    """
    try:
        interval_min = int(os.environ.get("SLACK_TRIAGE_INTERVAL_MIN", "15"))
    except ValueError:
        interval_min = 15

    if interval_min <= 0:
        log.info("slack triage disabled (SLACK_TRIAGE_INTERVAL_MIN=0)")
        return

    scheduler.add_job(
        _run_slack_triage,
        trigger=DateTrigger(run_date=datetime.now() + timedelta(seconds=60)),
        args=[client, interval_min],
        id="slack-triage-initial",
        replace_existing=True,
    )
    scheduler.add_job(
        _run_slack_triage,
        trigger=IntervalTrigger(minutes=interval_min, timezone="Asia/Jerusalem"),
        args=[client, interval_min],
        id="slack-triage-periodic",
        replace_existing=True,
    )
    log.info("slack triage scheduled every %d min", interval_min)


async def _run_slack_triage(client: AsyncWebClient, interval_min: int) -> None:
    """Refresh the triage canvas. Posts to #uri-assistant only on the first
    run (so the bot surfaces the link once) and on error; routine refreshes
    are silent to avoid channel spam."""
    from .slack_triage import TriageRunner, load_triage_config

    try:
        cfg = load_triage_config()
    except Exception as e:
        log.warning("slack triage skipped — missing config: %s", e)
        return

    try:
        result = await asyncio.to_thread(
            TriageRunner(cfg).run_once, next_refresh_minutes=interval_min
        )
    except Exception as e:
        log.exception("slack triage refresh failed: %s", e)
        return

    log.info(
        "slack triage: %s totals=%s",
        result.canvas_url,
        result.totals,
    )


def _sync_jobs(
    cfg: Config, db: DB, client: AsyncWebClient, scheduler: AsyncIOScheduler,
) -> None:
    """Make APScheduler's in-memory state match the DB.

    Polled every 5s. For every row in ('pending','registered') that doesn't
    already have a matching APScheduler job, register one. Idempotent —
    already-scheduled jobs are skipped via `scheduler.get_job()` so we don't
    spam logs.

    Restart resilience: APScheduler is in-memory only, so when the bot
    restarts every previously-`registered` task lost its in-memory job. This
    poll re-registers them on the first tick after startup.

    Past-due one-shot DateTriggers are NOT auto-fired — they're marked done
    with a `missed (stale)` log line. Rationale: when the bot has been down
    for hours/days, dumping accumulated reminders on the user is more annoying
    than helpful, and we can't tell from the DB whether they're still
    relevant. Cron jobs naturally roll forward to their next fire time so
    they're unaffected.
    """
    now = datetime.now(tz=ZoneInfo("Asia/Jerusalem"))
    for row in db.list_active():
        task_id = int(row["id"])
        job_id = f"task-{task_id}"
        if scheduler.get_job(job_id) is not None:
            continue

        schedule = row["schedule"]
        prompt = row["prompt"]
        try:
            trigger = _parse_trigger(schedule)
        except ValueError as e:
            log.error("task %d has bad schedule %r: %s — marking done", task_id, schedule, e)
            db.mark_done(task_id)
            continue

        if isinstance(trigger, DateTrigger):
            run_date = trigger.run_date
            if run_date.tzinfo is None:
                run_date = run_date.replace(tzinfo=ZoneInfo("Asia/Jerusalem"))
            if run_date < now:
                age = now - run_date
                log.warning(
                    "task %d missed (stale, %s past run_date %s) → marking done without firing: %s",
                    task_id, age, run_date.isoformat(), prompt[:80],
                )
                db.mark_done(task_id)
                continue

        is_recurring = isinstance(trigger, CronTrigger)
        was_pending = row["status"] == "pending"
        silent = bool(row["silent"]) if "silent" in row.keys() else False
        target_jid = (
            row["target_chat_jid"] if "target_chat_jid" in row.keys() else None
        )

        scheduler.add_job(
            _run_scheduled,
            trigger=trigger,
            args=[cfg, db, client, task_id, prompt, row["description"],
                  is_recurring, silent, target_jid],
            id=job_id,
            replace_existing=True,
        )
        if was_pending:
            db.mark_registered(task_id)
            log.info("registered task %d (%s) → %s", task_id, schedule, prompt[:80])
        else:
            log.info("re-registered task %d after restart (%s) → %s", task_id, schedule, prompt[:80])


def _parse_trigger(schedule: str) -> CronTrigger | DateTrigger:
    s = schedule.strip()
    if s.startswith("cron:"):
        return CronTrigger.from_crontab(s[5:].strip(), timezone="Asia/Jerusalem")
    dt = datetime.fromisoformat(s)
    # The self-MCP `schedule_task` documents `when` as an Asia/Jerusalem ISO
    # datetime, but APScheduler 3.x's DateTrigger defaults naive datetimes to
    # the *local* tz (which is UTC on the bot VM). That silently shifted every
    # one-shot 3h later. Attach Asia/Jerusalem explicitly when there's no tz.
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo("Asia/Jerusalem"))
    return DateTrigger(run_date=dt)


def _is_robyn_gmail_watch_prompt(prompt: str) -> bool:
    """True for the hourly Partner/Robyn Capital inbox watch scheduled task."""
    p = prompt.lower()
    return "robyn_watch_state.json" in prompt and "example.com" in p


async def _run_scheduled(
    cfg: Config,
    db: DB,
    client: AsyncWebClient | None,
    task_id: int,
    prompt: str,
    description: str | None,
    is_recurring: bool,
    silent: bool = False,
    target_chat_jid: str | None = None,
) -> None:
    log.info(
        "running scheduled task %d (target=%s): %s",
        task_id, target_chat_jid or ("slack" if not silent else "silent"), prompt[:80],
    )
    agent_failed = False
    if _is_robyn_gmail_watch_prompt(prompt):
        from .robyn_watch import run_robyn_gmail_watch

        try:
            await run_robyn_gmail_watch(cfg, model=cfg.gemini_model_fast)
        except Exception as e:  # noqa: BLE001 — surface any delivery / agent failure
            agent_failed = True
            log.error("scheduled task %d robyn watch failed: %s", task_id, e)
            reply = f":warning: robyn gmail watch error: `{e}`"
        else:
            reply = ""
    elif "daily_finance_whatsapp.py" in prompt:
        import subprocess
        log.info("scheduled task %d: running finance digest directly (bypass agent)", task_id)
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                ["/opt/assistant/.venv/bin/python",
                 "/opt/assistant/scripts/daily_finance_whatsapp.py"],
                cwd="/opt/assistant", capture_output=True, text=True, timeout=2400,
            )
            tail = ((proc.stderr or "") + (proc.stdout or ""))[-800:]
            if tail:
                log.info("finance digest output: %s", tail.replace("\n", " | "))
            if proc.returncode != 0:
                agent_failed = True
                reply = f":warning: finance digest exited {proc.returncode}: `{tail[-300:]}`"
            else:
                reply = ""
        except Exception as e:
            agent_failed = True
            reply = f":warning: finance digest error: `{e}`"
    elif "daily_tasks_whatsapp.py" in prompt:
        import subprocess
        log.info("scheduled task %d: running task reminder directly (bypass agent)", task_id)
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                ["/opt/assistant/.venv/bin/python",
                 "/opt/assistant/scripts/daily_tasks_whatsapp.py"],
                cwd="/opt/assistant", capture_output=True, text=True, timeout=180,
            )
            if proc.returncode != 0:
                agent_failed = True
                reply = (
                    f":warning: task reminder exited {proc.returncode}: "
                    f"`{((proc.stderr or '') + (proc.stdout or ''))[-300:]}`"
                )
            else:
                reply = ""
        except Exception as e:
            agent_failed = True
            reply = f":warning: task reminder error: `{e}`"
    elif "task_due_whatsapp.py" in prompt:
        import subprocess
        log.info("scheduled task %d: running due reminders directly (bypass agent)", task_id)
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                ["/opt/assistant/.venv/bin/python",
                 "/opt/assistant/scripts/task_due_whatsapp.py"],
                cwd="/opt/assistant", capture_output=True, text=True, timeout=180,
            )
            if proc.returncode != 0:
                agent_failed = True
                reply = (
                    f":warning: due reminders exited {proc.returncode}: "
                    f"`{((proc.stderr or '') + (proc.stdout or ''))[-300:]}`"
                )
            else:
                reply = ""
        except Exception as e:
            agent_failed = True
            reply = f":warning: due reminders error: `{e}`"
    elif "weekly_savings_whatsapp.py" in prompt:
        import subprocess
        log.info("scheduled task %d: running weekly savings note directly (bypass agent)", task_id)
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                ["/opt/assistant/.venv/bin/python",
                 "/opt/assistant/scripts/weekly_savings_whatsapp.py"],
                cwd="/opt/assistant", capture_output=True, text=True, timeout=180,
            )
            if proc.returncode != 0:
                agent_failed = True
                reply = (
                    f":warning: weekly savings exited {proc.returncode}: "
                    f"`{((proc.stderr or '') + (proc.stdout or ''))[-300:]}`"
                )
            else:
                reply = ""
        except Exception as e:
            agent_failed = True
            reply = f":warning: weekly savings error: `{e}`"
    elif "daily_cost_whatsapp.py" in prompt:
        import subprocess
        log.info("scheduled task %d: running daily cost report directly (bypass agent)", task_id)
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                ["/opt/assistant/.venv/bin/python",
                 "/opt/assistant/scripts/daily_cost_whatsapp.py"],
                cwd="/opt/assistant", capture_output=True, text=True, timeout=60,
            )
            if proc.returncode != 0:
                agent_failed = True
                reply = (
                    f":warning: daily cost report exited {proc.returncode}: "
                    f"`{((proc.stderr or '') + (proc.stdout or ''))[-300:]}`"
                )
            else:
                reply = ""
        except Exception as e:
            agent_failed = True
            reply = f":warning: daily cost report error: `{e}`"
    elif "prisha_daily_refresh.sh" in prompt or "prisha_monthly_refresh.py" in prompt:
        import subprocess
        log.info(
            "scheduled task %d: running prisha refresh directly (bypass agent)",
            task_id,
        )
        try:
            # Prefer the shell wrapper when the prompt names it; else the .py.
            if "prisha_daily_refresh.sh" in prompt:
                cmd = ["/opt/assistant/scripts/prisha_daily_refresh.sh"]
            else:
                cmd = [
                    "/opt/assistant/.venv/bin/python",
                    "/opt/assistant/scripts/prisha_monthly_refresh.py",
                ]
            proc = await asyncio.to_thread(
                subprocess.run,
                cmd,
                cwd="/opt/assistant",
                capture_output=True,
                text=True,
                timeout=900,
            )
            if proc.returncode != 0:
                agent_failed = True
                reply = (
                    f":warning: prisha refresh exited {proc.returncode}: "
                    f"`{((proc.stderr or '') + (proc.stdout or ''))[-300:]}`"
                )
            else:
                reply = ""
        except Exception as e:
            agent_failed = True
            reply = f":warning: prisha refresh error: `{e}`"
    else:
        try:
            result = await run_agent(
                prompt,
                chat_id=None,  # fresh chat each fire — scheduled tasks are one-shots
                model=cfg.gemini_model,
                workspace=cfg.workspace,
            )
            reply = result.text
        except AgentRunError as e:
            log.error("scheduled task %d agent failed: %s", task_id, e)
            reply = f":warning: scheduled task error: `{e}`"
            agent_failed = True

    if agent_failed:
        # Surface broken jobs. Slack if we have a client (work box); otherwise
        # log (personal box — a self-delivering task handles user-facing errors
        # in its own prompt, so we don't double-post into the group).
        if client is not None:
            await _post_slack(client, cfg, db, task_id, prompt, description, reply)
        else:
            log.error("scheduled task %d failed (no Slack to notify): %s", task_id, reply[:300])
    elif silent or _is_robyn_gmail_watch_prompt(prompt):
        # `silent` is authoritative: the task delivers its own output (e.g. a
        # script that sends to WhatsApp), so the scheduler stays quiet on
        # success. This is what prevents a self-delivering digest task from
        # ALSO posting the agent's narration as a second message.
        log.info("scheduled task %d done (silent — self-delivered)", task_id)
    elif target_chat_jid:
        # Deliver the agent's reply into the WhatsApp group.
        from .whatsapp_bridge import post_to_group

        from .whatsapp_listener import (
            _is_noop_whatsapp_reply,
            _strip_thinking_preamble,
        )

        reply = _strip_thinking_preamble((reply or "").strip())
        if _is_noop_whatsapp_reply(reply):
            log.info(
                "scheduled task %d done (noop reply — nothing posted to %s)",
                task_id, target_chat_jid,
            )
        elif not await post_to_group(cfg.whatsapp_bridge_url, target_chat_jid, reply):
            log.error(
                "scheduled task %d: WhatsApp delivery to %s failed",
                task_id, target_chat_jid,
            )
    else:
        # Slack delivery.
        await _post_slack(client, cfg, db, task_id, prompt, description, reply)

    if is_recurring:
        db.touch_ran(task_id)
    else:
        db.mark_done(task_id)


async def _post_slack(
    client: AsyncWebClient | None,
    cfg: Config,
    db: DB,
    task_id: int,
    prompt: str,
    description: str | None,
    reply: str,
) -> None:
    """Post a scheduled-task result/failure to #uri-assistant. No-ops (with a
    warning) when there's no Slack client — the Slack-less personal box only
    has a client for WhatsApp-targeted tasks, so a Slack-bound task there can't
    be delivered."""
    if client is None:
        log.warning(
            "scheduled task %d has no WhatsApp target and no Slack client — "
            "result not delivered: %s", task_id, reply[:200],
        )
        return
    header = f":alarm_clock: *Scheduled task #{task_id}*"
    if description:
        header += f" - {description}"
    header += f"\n_prompt:_ `{prompt[:200]}`"
    text = f"{header}\n\n{reply}"
    if len(text) > 39_000:
        text = text[:39_000] + "\n\n_…truncated_"
    try:
        resp = await client.chat_postMessage(channel=cfg.slack_channel_id, text=text)
        posted_ts = resp.get("ts")
        if posted_ts:
            db.mark_bot_posted(posted_ts)
    except SlackApiError as e:
        log.error("failed to post scheduled result: %s", e.response.get("error"))
