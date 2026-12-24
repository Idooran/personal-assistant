"""WhatsApp-only entry point — the WhatsApp listener plus a Slack-less
scheduler, no Slack socket.

Used on the personal box (Kamatera) which has no Slack workspace. The full bot
entry point (`python -m bot`) still wires up Slack for the work VM. The
scheduler here drives WhatsApp-targeted scheduled tasks (those created via the
`schedule_task` MCP tool with a `whatsapp_group`); their results are delivered
to the bridge, so no Slack client is needed.

Run `python -m bot.whatsapp_only --selfcheck` to verify the deployment (bridge
DB, transcribe + TTS runners, MiniMax key, group name→JID resolution).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal

from .config import load_config, setup_logging
from .db import DB
from .mcp_setup import ensure_mcps, ensure_self_mcp
from .gan_photos import run_gan_photos_loop
from .scheduler import run_scheduler_loop
from .whatsapp_listener import WhatsAppListener

log = logging.getLogger("bot.whatsapp_only")


async def _main() -> None:
    cfg = load_config()
    setup_logging(cfg.log_level)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    # Zero-AI relay: poll WhatsApp, POST matching messages to GROK_WEBHOOK_URL,
    # and accept authenticated /reply callbacks. No MCP, scheduler, or LLM.
    if cfg.agent_cli == "relay":
        from .whatsapp_relay import run_relay

        log.info("starting whatsapp relay mode ($0 AI cost)")
        await run_relay(cfg, stop)
        log.info("bye")
        return

    log.info(
        "starting whatsapp-only listener (workspace=%s, groups=%s, trigger=%r)",
        cfg.workspace, list(cfg.whatsapp_groups), cfg.whatsapp_trigger,
    )
    if not cfg.whatsapp_groups:
        log.error("no WHATSAPP_GROUPS configured — nothing to listen for")
        return

    ensure_mcps(cfg.workspace)
    ensure_self_mcp(cfg.workspace)

    db = DB(cfg.db_path)

    listener = WhatsAppListener(cfg, db)
    # Listener returns on stop; the scheduler loops forever, so cancel it once
    # we're shutting down. No Slack client → only WhatsApp-targeted tasks fire.
    listener_task = asyncio.create_task(listener.run(stop), name="wa-listener")
    scheduler_task = asyncio.create_task(
        run_scheduler_loop(cfg, db, client=None), name="wa-scheduler"
    )
    aviv_task = asyncio.create_task(run_gan_photos_loop(cfg, stop), name="gan-photos")
    try:
        await stop.wait()
        # Drain any in-flight agent run / WhatsApp reply before tearing down
        # so a systemd restart never cuts off an active response mid-turn.
        from .agent_runner import active_run_count

        if active_run_count() > 0:
            log.info(
                "shutdown requested with %d active run(s); draining up to 25s",
                active_run_count(),
            )
            for _ in range(50):
                if active_run_count() == 0:
                    break
                await asyncio.sleep(0.5)
            log.info("drain finished (remaining active=%d)", active_run_count())
    finally:
        scheduler_task.cancel()
        listener_task.cancel()
        aviv_task.cancel()
        await asyncio.gather(
            listener_task, scheduler_task, aviv_task, return_exceptions=True
        )
    log.info("bye")


def main() -> None:
    ap = argparse.ArgumentParser(prog="bot.whatsapp_only")
    ap.add_argument(
        "--selfcheck",
        action="store_true",
        help="Run health checks (bridge DB, transcribe/TTS runners, MiniMax "
        "key, group resolution) and exit with code 0 iff all critical checks pass.",
    )
    args = ap.parse_args()
    if args.selfcheck:
        from .selfcheck import run_selfcheck

        cfg = load_config()
        setup_logging(cfg.log_level)
        raise SystemExit(run_selfcheck(cfg))
    asyncio.run(_main())


if __name__ == "__main__":
    main()
