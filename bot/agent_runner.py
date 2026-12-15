"""Spawns the configured CLI (``cursor-agent`` or ``claude``) in print +
stream-json mode and parses its events.

Two-CLI deployment
------------------
The same code runs on two boxes that disagree on the subprocess to spawn:

- **Azure work VM** — ``BOT_AGENT_CLI=claude``. Authed against the user's work
  Claude plan. Invokes ``claude --print --output-format stream-json --verbose
  --dangerously-skip-permissions --model <id> --mcp-config <.cursor/mcp.json>
  [--resume <session_id>] <prompt>`` with cwd pinned to the workspace so
  Claude can find the same session transcript on resume.
- **Kamatera personal VM** — ``BOT_AGENT_CLI`` unset (or ``cursor-agent``).
  Invokes ``cursor-agent --print --output-format stream-json --model <id>
  --approve-mcps --force --trust --workspace <path> [--resume <id>] <prompt>``
  exactly as before.

Both emit a near-identical NDJSON wire format (top-level ``session_id`` on
every event, ``type=assistant`` with ``message.content[].text`` blocks, a
final ``type=result`` with ``is_error`` and ``result``), so ``_ingest_event``
parses both without branching.

Design note on chat creation
----------------------------
``cursor-agent create-chat`` has a nasty quirk: the chat it produces is
permanently locked to whichever MCPs happened to register synchronously during
that one-shot invocation. In practice that's just the absolute-path MCPs
(flights, slack-*) and gmail, calendar, notion etc. never make it in. So we
*never* pre-create. The first run in a thread is issued without ``--resume``,
we harvest the fresh ``session_id`` from the init event, and all subsequent
runs resume that chat, which keeps the MCP set from that first run.

That set is only ``uri-assistant-self`` and ``mcp-gateway``. Other servers
are named in one prompt line and started by the gateway when the model calls
``mcp_load`` or ``mcp_call``. A chat minted before that switch still has the
old full set, so its stored chat id has to be cleared once.

``claude`` does not share this quirk — MCPs are reloaded from
``--mcp-config`` on every invocation, including resumes — but the
"no pre-create, harvest session_id from init, then resume" pattern is the
same shape regardless, so the chat-id state-machine is identical for both.

Every invocation runs in its own process group (``start_new_session=True``)
so the Stop button can SIGTERM the whole tree (the CLI + its MCP children)
with a single ``killpg``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import signal
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class AgentRunError(RuntimeError):
    pass


class AgentCancelled(RuntimeError):
    pass


@dataclass
class AgentResult:
    chat_id: str
    text: str
    model: str = ""  # echoed back from cursor-agent's init event when available
    prompt_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    cost_usd: float = 0.0


@dataclass(eq=False)
class AgentHandle:
    """A running agent invocation (CLI subprocess or Antigravity SDK run).

    Exposes a cancel() hook.

    ``eq=False`` keeps identity-based equality + hashing (the default
    ``@dataclass`` would set ``__hash__ = None`` because it generates a
    field-based ``__eq__``, which then breaks ``_active_handles.add(handle)``
    in spawn_agent — caught in production as `spawn failed: unhashable type:
    'AgentHandle'`). Two handles wrapping different runs are never
    "equal" anyway; we treat each invocation as a unique object.
    """
    proc: asyncio.subprocess.Process | None = None
    cancelled: bool = field(default=False)
    _sdk_params: dict[str, Any] | None = field(default=None, repr=False)
    _sdk_task: asyncio.Task[Any] | None = field(default=None, repr=False)

    def cancel(self, reason: str = "stopped by user") -> None:
        if self.cancelled:
            return
        self.cancelled = True
        if self._sdk_task is not None:
            if not self._sdk_task.done():
                self._sdk_task.cancel()
                log.info("cancelled antigravity SDK task (%s)", reason)
            return
        if self.proc is None or self.proc.returncode is not None:
            return
        pid = self.proc.pid
        try:
            os.killpg(pid, signal.SIGTERM)
            log.info("sent SIGTERM to pgid=%d (%s)", pid, reason)
        except ProcessLookupError:
            pass


# cursor-agent starts one WhatsApp MCP server per turn and often does not
# reap it. The process gets reparented to init and sits forever. On the
# personal box that is one orphan per hourly job; after a few days RAM is
# gone and tool calls drag until the agent hits its deadline.
_ORPHAN_MCP_MARKERS = (
    "whatsapp-mcp-server/.venv/bin/python3",
)


def reap_orphan_mcp_servers() -> int:
    """SIGTERM MCP servers whose parent is init. Live agent children keep
    their cursor-agent parent, so they are left alone."""
    proc = os.listdir("/proc") if os.path.isdir("/proc") else []
    killed = 0
    for name in proc:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                raw = f.read()
            # comm is inside parentheses and may contain spaces.
            rest = raw[raw.rfind(")") + 2:].split()
            ppid = int(rest[1])
            if ppid != 1:
                continue
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
        except (OSError, IndexError, ValueError):
            continue
        if not any(marker in cmd for marker in _ORPHAN_MCP_MARKERS):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            killed += 1
        except ProcessLookupError:
            pass
    if killed:
        log.info("reaped %d orphan mcp process(es)", killed)
    return killed


# Module-level registry of in-flight agent runs. Used by restart_watcher to
# defer a restart until all runs have drained — both Slack-triggered runs
# (tracked separately in Dispatcher.active for the Stop button) and scheduler-
# triggered runs (no other tracking exists). Spawn registers, wait_agent
# always cleans up in its finally.
_active_handles: set["AgentHandle"] = set()

# Separate registry for *post-agent* delivery work — e.g. Slack chunked posts
# in `ProgressTracker.finalize` after `wait_agent` returns, or WhatsApp
# multi-chunk replies. The cursor-agent subprocess has already exited by
# then, so `_active_handles` is empty and a naive drain would let systemd
# SIGTERM us mid-post. Restart watcher checks both counters.
#
# Use the `track_delivery()` async context manager around the delivery work;
# it registers/deregisters automatically and never leaks tokens even on
# exceptions.
_active_deliveries: set[object] = set()


def active_run_count() -> int:
    """Number of in-flight cursor-agent subprocesses + post-agent deliveries.

    Both count: a subprocess that's still streaming JSON, and a Slack/WA
    handler that's finished waiting on cursor-agent but is still pushing
    the reply out in chunks. Restart must defer until both are zero so a
    long reply isn't truncated mid-flight.
    """
    return len(_active_handles) + len(_active_deliveries)


class track_delivery:
    """Async context manager that pins one slot in `_active_deliveries`.

    Wrap the post-agent delivery work (chat_update + chunked chat_postMessage,
    WhatsApp /send loop, etc.) so restart_watcher waits for it.
    """

    def __init__(self) -> None:
        self._token: object | None = None

    async def __aenter__(self) -> "track_delivery":
        token = object()
        _active_deliveries.add(token)
        self._token = token
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._token is not None:
            _active_deliveries.discard(self._token)
            self._token = None


# Mode-specific system prompts. Prefixed to every cursor-agent invocation
# when WORK_ONLY_MODE=1 or PERSONAL_ONLY_MODE=1 (set per-box via the env file).
# cursor-agent has no first-class system-prompt flag in --print mode, so we
# inline it into the user prompt; this is good enough because cursor-agent
# treats the first prompt of a session as the primary directive and
# AGENTS.md picks up the rest as workspace context.
#
# Worded to make the agent ASK before doing anything out-of-scope rather than
# refuse outright, and to NOT volunteer information about the other box (the
# user knows where their other PA lives; we don't need to gossip).
_WORK_ONLY_SYSTEM_PROMPT = (
    "[SYSTEM - WORK-ONLY ASSISTANT]\n"
    "You are the user's WORK assistant. This instance is configured for Island "
    "(work) tasks only.\n"
    "\n"
    "Already loaded: schedule_task, snooze_task, unsnooze_task, "
    "list_task_snoozes. Every other server stays unloaded, so its endpoints "
    "are not in context. Call mcp_load with one server name, then mcp_call. "
    "If you already know the tool name, mcp_call starts that server. Load "
    "only the server this message needs.\n"
    "{LAZY_SERVERS}\n"
    "\n"
    "NOT connected here: personal Gmail (you@example.com), partner's Gmail, "
    "personal Google Calendar nickname, finance scraper (MAX/Isracard/Amex), "
    "Ordernet broker, Swiftness pension, Prisha retirement dashboard, ontopo "
    "restaurant booking, google-maps, flights/airbnb/hotels travel search, "
    "Hetzner. Any tool calls to those MCPs WILL FAIL.\n"
    "\n"
    "If the user's request looks personal - personal expenses, family (Partner, "
    "Child, Family), retirement / pension / Prisha, personal travel, restaurant "
    "booking, personal email / calendar, Hetzner, anything money-related that "
    "isn't an Island expense report - STOP and tell the user: 'This is a "
    "personal-life ask and I'm the work assistant. Want me to proceed with "
    "what work tools I have, or is this for your other context?'. Do NOT "
    "speculate about where the personal MCPs live or which other machine the "
    "user should use. Do not silently try work tools as a substitute (e.g. "
    "don't send a personal-life update to work Slack just because you can).\n"
    "\n"
    "WhatsApp note: only the 'עוזר אישי - עבודה' group is in scope here. Don't "
    "auto-push family updates, retirement snapshots, or money summaries via "
    "WhatsApp from here.\n"
    "\n"
    "Now, the user request follows:\n"
    "---\n"
)


# Personal-only system prompt. Mirror of the work-only one for the personal
# box (PERSONAL_ONLY_MODE=1). Tells the agent it has the personal MCPs and
# should NOT pretend to have work tools.
_PERSONAL_ONLY_SYSTEM_PROMPT = (
    "[SYSTEM - PERSONAL-ONLY ASSISTANT]\n"
    "You are the user's PERSONAL assistant. This instance is configured for "
    "personal-life tasks only.\n"
    "\n"
    "Already loaded: schedule_task, snooze_task, unsnooze_task, "
    "list_task_snoozes. Every other server stays unloaded, so its endpoints "
    "are not in context. Call mcp_load with one server name, then mcp_call. "
    "If you already know the tool name, mcp_call starts that server. Load "
    "only the server this message needs.\n"
    "{LAZY_SERVERS}\n"
    "\n"
    "NOT connected here: work Gmail (work@example.com), work calendar, Island "
    "Slack, work GitHub, work Notion (the `notion` MCP). Any tool calls to "
    "those MCPs WILL FAIL. Personal tasks go through notion-personal only.\n"
    "\n"
    "If the user's request looks like a work task - Island Slack, work email "
    "/ calendar, Island GitHub PRs, work Notion, Island infrastructure - "
    "STOP and tell the user: 'This is a work ask and I'm the personal "
    "assistant. Want me to proceed with the personal tools I have, or is "
    "this for your other context?'. Do NOT speculate about where the work "
    "MCPs live. Do not silently substitute personal tools for work ones.\n"
    "\n"
    "WhatsApp note: money notes and the Saturday 18:00 task note go to "
    "'עוזר אישי' (the user and household). 'עוזר אישי - פרטי' is User alone. The work "
    "group is out of scope. The task note lists open items, then suggests a "
    "specific action only where you can do it (Maccabi booking or a "
    "prescription, a Shufersal order, a Portugal embassy appointment and "
    "passport, a form, an email, the calendar, travel, a restaurant, a card "
    "charge, a sale listing). Do not offer to do physical chores. When asked "
    "to schedule something, use schedule_task with whatsapp_group set to the "
    "group you were asked in (its JID, given in the WhatsApp prompt) or "
    "another group the user names, so the result is delivered to the right "
    "group. Task snoozes: call snooze_task (number or title from the last "
    "reminder, until=YYYY-MM-DD) or unsnooze_task. The file is "
    "bot/data/task_memory.json. A snooze hides the task through that date; "
    "the next Saturday note brings it back. Shared family tasks use "
    "add_task, list_tasks, complete_task, and snooze_task against the Tasks "
    "database only (see `.cursor/skills/shared-tasks/SKILL.md`). A chat in "
    "WHATSAPP_TASKS_ONLY_GROUPS is locked in code to those tools.\n"
    "\n"
    "Now, the user request follows:\n"
    "---\n"
)


def _fill_lazy_servers(template: str, workspace: Path | None) -> str:
    line = ""
    if workspace is not None:
        from .mcp_setup import lazy_server_line

        line = lazy_server_line(workspace)
    if not line:
        line = (
            "Server list is not on disk yet. Call mcp_load with the server "
            "name you need."
        )
    return template.replace("{LAZY_SERVERS}", line)


def _maybe_prepend_mode_preamble(prompt: str, workspace: Path | None = None) -> str:
    """Inline a mode-specific system prompt based on env flags.

    WORK_ONLY_MODE=1 and PERSONAL_ONLY_MODE=1 are mutually exclusive; if both
    are set, work wins (defensive - never silently relax a stricter scope).
    """
    work_flag = os.environ.get("WORK_ONLY_MODE", "").strip().lower()
    if work_flag in {"1", "true", "yes", "on"}:
        return _fill_lazy_servers(_WORK_ONLY_SYSTEM_PROMPT, workspace) + prompt
    personal_flag = os.environ.get("PERSONAL_ONLY_MODE", "").strip().lower()
    if personal_flag in {"1", "true", "yes", "on"}:
        return _fill_lazy_servers(_PERSONAL_ONLY_SYSTEM_PROMPT, workspace) + prompt
    return prompt


# Back-compat alias for callers that still import the old name.
_maybe_prepend_work_only_preamble = _maybe_prepend_mode_preamble


def _selected_cli() -> str:
    """Read ``BOT_AGENT_CLI`` at spawn time. Lowercased, empty → cursor-agent.

    Supported values: ``cursor-agent`` (default), ``claude``, ``antigravity``
    (aliases ``antigravity-sdk``, ``agy``).

    Read inside ``spawn_agent`` rather than at import time so a process
    restart isn't needed if the env file is hot-edited (matters on the box
    where systemd EnvironmentFile is reloaded by the restart_watcher).
    """
    raw = os.environ.get("BOT_AGENT_CLI", "").strip().lower() or "cursor-agent"
    if raw in {"antigravity", "antigravity-sdk", "agy"}:
        return "antigravity"
    return raw


def _parse_mdc_rule(path: Path) -> tuple[bool, str]:
    """Return ``(always_apply, body)`` for a Cursor ``.mdc`` rule file."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    always_apply = False
    body = raw
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) == 3:
            header, body = parts[1], parts[2]
            if re.search(
                r"^\s*alwaysApply\s*:\s*true\s*$",
                header,
                re.MULTILINE | re.IGNORECASE,
            ):
                always_apply = True
    return always_apply, body.strip()


def _load_mcp_servers_for_sdk(
    workspace: Path, tool_policy: str | None = None
) -> list[Any]:
    """Convert ``.cursor/mcp.json`` stdio entries to Antigravity SDK configs."""
    from .tool_policy import TASKS_ONLY, overlay_mcp_env
    from google.antigravity import types as ag_types

    mcp_path = workspace / ".cursor" / "mcp.json"
    if not mcp_path.exists():
        return []
    try:
        data = json.loads(mcp_path.read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError) as e:
        log.warning("antigravity: failed to read %s: %s", mcp_path, e)
        return []
    servers_raw = data.get("mcpServers") or {}
    if not isinstance(servers_raw, dict):
        return []
    out: list[Any] = []
    for name, spec in servers_raw.items():
        if not isinstance(spec, dict):
            continue
        command = str(spec.get("command") or "").strip()
        if not command:
            continue
        args = [str(a) for a in (spec.get("args") or [])]
        env_raw = spec.get("env")
        env: dict[str, str] = overlay_mcp_env(
            {str(k): str(v) for k, v in env_raw.items()}
            if isinstance(env_raw, dict)
            else {},
            tool_policy,
        )
        # Ensure `python -m bot.*` MCPs (uri-assistant-self, mcp-gateway)
        # resolve the `bot` package regardless of localharness's cwd.
        ws_str = str(workspace)
        existing_py = env.get("PYTHONPATH", "")
        if ws_str not in existing_py.split(os.pathsep):
            env["PYTHONPATH"] = (
                f"{ws_str}{os.pathsep}{existing_py}" if existing_py else ws_str
            )
        kwargs: dict[str, Any] = {
            "name": str(name),
            "command": command,
            "args": args,
            "env": env,
        }
        # Tasks-only turns cannot view_file, which the SDK otherwise uses to
        # read MCP schemas. Eager-load the two local servers instead.
        if tool_policy == TASKS_ONLY:
            kwargs["force_all_tools_eager"] = True
        out.append(ag_types.McpStdioServer(**kwargs))
    return out


_PERSONAL_LEAN_BEHAVIOR = (
    "You are a helpful personal AI assistant.\n"
    "- Style: direct, warm, concise bullets; match user's language (Hebrew if Hebrew); "
    "no em-dash/en-dash (use `-`), no corporate filler. On WhatsApp use crisp *bold* and tasteful emojis (max 1/bullet).\n"
    "- Confirmation gates: ALWAYS confirm before sending email, modifying calendar invites with other attendees, "
    "booking/paying for flights/hotels/orders (unless user just confirmed that exact total), or deleting Notion pages.\n"
    "- Accounts & tools (lazy-loaded via `mcp_load`/`mcp_call`): Gmail `gmail-personal` (`you@example.com`) and "
    "`gmail-noa`; Calendar `google-calendar` (`account='personal'`); Notion `notion-personal`; plus shufersal, wolt, "
    "aliexpress, iherb, maccabi, ontopo, ordernet, whatsapp, flights, hotels, google-maps.\n"
    "- Tool efficiency (important for latency & API cost): batch related DB/file/MCP inspections into a SINGLE "
    "script or parallel tool calls instead of running many tiny sequential `run_command` / `view_file` steps; "
    "keep command stdout concise (print summaries/aggregates, not raw dumps); only edit channel-memory files "
    "when a genuinely new durable fact was learned.\n"
    "- On-demand docs (read ONLY when relevant — do not preload):\n"
    "  * Sensitive PII (IDs/cards/passwords): `.cursor/private-context.md` (never echo unsolicited or copy to rules).\n"
    "  * MCP account/re-auth details: `.cursor/rules/mcp-accounts.mdc`.\n"
    "  * Full project/ongoing context: `.cursor/rules/personal-assistant-context.mdc`.\n"
    "  * Domain workflows: `.cursor/skills/<name>/SKILL.md` (shared-tasks, aliexpress-cart, grocery-basket, text-to-speech, "
    "transcribe-audio, calendar-triage, expense-tracking, iherb, travel-planning). "
    "Family tasks: add_task / list_tasks / complete_task / snooze_task on the Tasks database only."
)


def _build_antigravity_system_instructions(
    workspace: Path, tool_policy: str | None = None
) -> Any:
    """Build lean ``TemplatedSystemInstructions`` with on-demand doc pointers.

    On PERSONAL_ONLY_MODE we avoid dumping 27KB of work-heavy/re-auth `.mdc`
    files into every turn — instead we inject compact core rules + file paths
    so the agent loads detail files only when a task actually needs them.
    """
    from google.antigravity import types as ag_types

    sections: list[ag_types.SystemInstructionSection] = []

    mode_prefix = _maybe_prepend_mode_preamble("", workspace)
    if mode_prefix:
        cleaned = re.sub(
            r"\n*Now, the user request follows:\n---\n*$",
            "",
            mode_prefix,
        ).strip()
        if cleaned:
            sections.append(
                ag_types.SystemInstructionSection(
                    title="Deployment Mode & MCP Scope",
                    content=cleaned,
                )
            )

    from .tool_policy import TASKS_ONLY

    if tool_policy == TASKS_ONLY:
        sections.append(
            ag_types.SystemInstructionSection(
                title="Tasks-only chat",
                content=(
                    "This WhatsApp chat is tasks-only. The runtime refuses every "
                    "tool except add_task, list_tasks, complete_task, snooze_task, "
                    "unsnooze_task, list_task_snoozes, and Notion calls that stay "
                    "inside the Tasks database. Do not try shell, files, Gmail, "
                    "calendar, shopping, payments, or schedule_task. If a tool "
                    "returns ERROR, tell the chat and stop."
                ),
            )
        )

    personal_flag = os.environ.get("PERSONAL_ONLY_MODE", "").strip().lower()
    if personal_flag in {"1", "true", "yes", "on"}:
        sections.append(
            ag_types.SystemInstructionSection(
                title="Core Behavior & On-Demand Context",
                content=_PERSONAL_LEAN_BEHAVIOR,
            )
        )
        return ag_types.TemplatedSystemInstructions(sections=sections)

    rules_dir = workspace / ".cursor" / "rules"
    if rules_dir.is_dir():
        for mdc in sorted(rules_dir.glob("*.mdc")):
            try:
                always_apply, body = _parse_mdc_rule(mdc)
            except OSError as e:
                log.warning("antigravity: could not read rule %s: %s", mdc, e)
                continue
            if always_apply and body:
                sections.append(
                    ag_types.SystemInstructionSection(
                        title=f"Rule: {mdc.stem}",
                        content=body,
                    )
                )

    if not sections:
        return None
    return ag_types.TemplatedSystemInstructions(sections=sections)


def _build_antigravity_model_target(model: str) -> Any:
    """Resolve a model string (optional ``:thinking_level`` suffix) to a ModelTarget."""
    from google.antigravity import types as ag_types

    api_key = (
        os.environ.get("GEMINI_API_KEY", "").strip()
        or os.environ.get("ANTIGRAVITY_API_KEY", "").strip()
    )
    if not api_key:
        raise AgentRunError(
            "GEMINI_API_KEY (or ANTIGRAVITY_API_KEY) must be set for BOT_AGENT_CLI=antigravity"
        )
    use_vertex = os.environ.get("GOOGLE_GENAI_USE_VERTEXAI", "").strip().lower() in {
        "1", "true", "yes", "on",
    }

    model_name = (model or "gemini-4-hydrogen").strip()
    thinking_level = None
    if ":" in model_name:
        base, _, level_raw = model_name.rpartition(":")
        level_map = {
            "minimal": ag_types.ThinkingLevel.MINIMAL,
            "low": ag_types.ThinkingLevel.LOW,
            "medium": ag_types.ThinkingLevel.MEDIUM,
            "high": ag_types.ThinkingLevel.HIGH,
            "xhigh": ag_types.ThinkingLevel.EXTRA_HIGH,
            "extra_high": ag_types.ThinkingLevel.EXTRA_HIGH,
        }
        mapped = level_map.get(level_raw.strip().lower())
        if mapped is not None and base:
            model_name = base
            thinking_level = mapped

    options = (
        ag_types.GeminiModelOptions(thinking_level=thinking_level)
        if thinking_level is not None
        else None
    )
    if use_vertex:
        endpoint: Any = ag_types.VertexEndpoint(api_key=api_key, options=options)
    else:
        endpoint = ag_types.GeminiAPIEndpoint(api_key=api_key, options=options)

    return ag_types.ModelTarget(
        name=model_name,
        types=[ag_types.ModelType.TEXT],
        endpoint=endpoint,
    )


def _antigravity_save_dir(workspace: Path) -> Path:
    raw = os.environ.get("BOT_DATA_DIR", "").strip()
    data_dir = Path(raw) if raw else (workspace / "bot" / "data")
    if not data_dir.is_absolute():
        data_dir = workspace / data_dir
    save_dir = data_dir / "antigravity_sessions"
    save_dir.mkdir(parents=True, exist_ok=True)
    return save_dir


def _tasks_only_policies(policy_api, servers):
    """Alias so tests can see the tasks-only Antigravity rules are wired here."""
    from .tool_policy import build_tasks_only_policy_rules

    return build_tasks_only_policy_rules(policy_api, servers)


def _build_antigravity_config(
    *,
    chat_id: str | None,
    model: str,
    workspace: Path,
    tool_policy: str | None = None,
) -> Any:
    """Construct ``LocalAgentConfig`` matching the assistant's workspace, MCPs, and rules."""
    import google.antigravity as ag
    from google.antigravity import hooks as ag_hooks
    from google.antigravity import types as ag_types

    from .tool_policy import TASKS_ONLY, TASKS_ONLY_BUILTIN_NAMES

    model_target = _build_antigravity_model_target(model)
    mcp_servers = _load_mcp_servers_for_sdk(workspace, tool_policy)
    sys_instructions = _build_antigravity_system_instructions(workspace, tool_policy)
    save_dir = _antigravity_save_dir(workspace)
    tasks_only = tool_policy == TASKS_ONLY

    skills_dir = workspace / ".cursor" / "skills"
    skills_paths = [str(skills_dir)] if skills_dir.is_dir() else None

    # Allow access to workspace plus $HOME (WhatsApp bridge media store,
    # Gmail/Calendar credentials, external helper repos).
    workspaces = [str(workspace)]
    if not tasks_only:
        home_str = str(Path.home())
        if home_str not in workspaces:
            workspaces.append(home_str)

    if tasks_only:
        enabled_tools = [
            tool
            for tool in ag_types.BuiltinTools
            if tool.value in TASKS_ONLY_BUILTIN_NAMES
        ]
        capabilities = ag.CapabilitiesConfig(
            enable_subagents=False,
            enabled_tools=enabled_tools,
            mcp_max_output_bytes=24576,
            tool_output_truncation_config=ag_types.ToolOutputTruncationConfig(
                max_tokens=3000,
            ),
        )
        policies = _tasks_only_policies(ag_hooks.policy, mcp_servers)
    else:
        disabled_tools = [
            ag_types.BuiltinTools.INVOKE_SUBAGENT,
            ag_types.BuiltinTools.RUN_WORKFLOW,
            ag_types.BuiltinTools.ASK_QUESTION,
            ag_types.BuiltinTools.SCHEDULE,
            ag_types.BuiltinTools.GENERATE_IMAGE,
            ag_types.BuiltinTools.FIND_FILE,
            ag_types.BuiltinTools.SEARCH_DIR,
        ]
        capabilities = ag.CapabilitiesConfig(
            enable_subagents=False,
            disabled_tools=disabled_tools,
            mcp_max_output_bytes=24576,
            tool_output_truncation_config=ag_types.ToolOutputTruncationConfig(
                max_tokens=3000,
            ),
        )
        policies = [ag_hooks.policy.allow_all()]
    kwargs: dict[str, Any] = {
        "models": [model_target],
        "system_instructions": sys_instructions,
        "capabilities": capabilities,
        "compaction_config": ag_types.CompactionConfig(
            token_threshold=120000,
        ),
        "policies": policies,
        "mcp_servers": mcp_servers or None,
        "workspaces": workspaces,
        "skills_paths": skills_paths,
        "save_dir": str(save_dir),
    }
    if chat_id:
        kwargs["conversation_id"] = chat_id
        kwargs["session_continuation_mode"] = (
            ag_types.SessionContinuationMode.CREATE_OR_RESUME
        )
    return ag.LocalAgentConfig(**kwargs)


class _HarnessNoiseFilter(logging.Filter):
    """Filter out noisy Go info-level stderr lines from localharness so ERROR
    searches in journald only surface real problems."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "harness stderr: ERROR: logging before google.Init: I" in msg:
            return False
        return True


_noise_filter_installed = False


def _ensure_harness_noise_filter() -> None:
    global _noise_filter_installed
    if _noise_filter_installed:
        return
    root_logger = logging.getLogger()
    root_logger.addFilter(_HarnessNoiseFilter())
    _noise_filter_installed = True


_SECRET_KEY_RE = re.compile(r"(key|token|secret|pass|cookie|auth|cred)", re.IGNORECASE)


def _preview_sdk_args(args: Any) -> str:
    if not isinstance(args, dict) or not args:
        return ""
    bits: list[str] = []
    for k, v in list(args.items())[:4]:
        ks = str(k)
        if _SECRET_KEY_RE.search(ks):
            bits.append(f"{ks}=***")
        else:
            vs = repr(v)
            if len(vs) > 60:
                vs = vs[:57] + "..."
            bits.append(f"{ks}={vs}")
    return ", ".join(bits)


def _snapshot_rules_sizes(workspace: Path) -> dict[str, int]:
    raw = os.environ.get("BOT_DATA_DIR", "").strip()
    data_dir = Path(raw) if raw else (workspace / "bot" / "data")
    if not data_dir.is_absolute():
        data_dir = workspace / data_dir
    rules_dir = data_dir / "rules"
    if not rules_dir.is_dir():
        return {}
    out: dict[str, int] = {}
    for p in rules_dir.glob("*.md"):
        try:
            out[p.name] = p.stat().st_size
        except OSError:
            pass
    return out


def _append_run_audit(workspace: Path, record: dict[str, Any]) -> None:
    raw = os.environ.get("BOT_DATA_DIR", "").strip()
    data_dir = Path(raw) if raw else (workspace / "bot" / "data")
    if not data_dir.is_absolute():
        data_dir = workspace / data_dir
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        audit_path = data_dir / "agent_runs.jsonl"
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with audit_path.open("a", encoding="utf-8") as f:
            f.write(line)
        # Keep the audit log bounded (~1000 recent runs)
        if audit_path.stat().st_size > 512 * 1024:
            lines = audit_path.read_text(encoding="utf-8").splitlines()[-1000:]
            audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


async def _run_antigravity_sdk(
    params: dict[str, Any],
    *,
    on_event: EventHandler | None = None,
) -> AgentResult:
    """Execute one turn via the Antigravity Python SDK and stream events."""
    import datetime as _dt
    import google.antigravity as ag
    from google.antigravity import types as ag_types

    _ensure_harness_noise_filter()

    prompt: str = params["prompt"]
    chat_id: str | None = params["chat_id"]
    model: str = params["model"]
    workspace: Path = params["workspace"]

    t0 = time.monotonic()
    rules_before = _snapshot_rules_sizes(workspace)

    config = _build_antigravity_config(
        chat_id=chat_id,
        model=model,
        workspace=workspace,
        tool_policy=params.get("tool_policy"),
    )

    blocks_by_step: dict[int, list[str]] = {}
    step_order: list[int] = []
    tool_calls_log: list[str] = []
    tool_errors: list[str] = []
    tool_starts: dict[str, tuple[str, float]] = {}
    prompt_tokens = 0
    cached_tokens = 0
    output_tokens = 0
    thought_tokens = 0
    conv_id = ""

    try:
        async with ag.Agent(config) as agent:
            init_sid = agent.conversation_id or chat_id or ""
            await _invoke_callback(
                on_event,
                {
                    "type": "system",
                    "subtype": "init",
                    "session_id": init_sid,
                    "model": model,
                },
            )
            response = await agent.chat(prompt)
            async for chunk in response.chunks:
                if isinstance(chunk, ag_types.Text):
                    if chunk.text:
                        idx = chunk.step_index
                        if idx not in blocks_by_step:
                            blocks_by_step[idx] = []
                            step_order.append(idx)
                        blocks_by_step[idx].append(chunk.text)
                        await _invoke_callback(
                            on_event,
                            {
                                "type": "assistant",
                                "session_id": agent.conversation_id or init_sid,
                                "message": {
                                    "content": [{"type": "text", "text": chunk.text}],
                                },
                            },
                        )
                elif isinstance(chunk, ag_types.ToolCall):
                    tname = str(chunk.name)
                    tid = chunk.id or f"{tname}-{len(tool_calls_log)}"
                    tool_starts[tid] = (tname, time.monotonic())
                    arg_prev = _preview_sdk_args(chunk.args)
                    label = tname
                    if tname in ("mcp_call", "mcp_load") and isinstance(chunk.args, dict):
                        srv = chunk.args.get("server", "")
                        sub = chunk.args.get("tool", "")
                        label = f"{tname}:{srv}.{sub}" if sub else f"{tname}:{srv}"
                    tool_calls_log.append(label)
                    log.info(
                        "antigravity tool_call: %s(%s)",
                        tname,
                        arg_prev,
                    )
                    await _invoke_callback(
                        on_event,
                        {
                            "type": "assistant",
                            "session_id": agent.conversation_id or init_sid,
                            "message": {
                                "content": [{
                                    "type": "tool_use",
                                    "id": chunk.id or "",
                                    "name": tname,
                                    "input": chunk.args,
                                }],
                            },
                        },
                    )
                elif isinstance(chunk, ag_types.ToolResult):
                    tname = str(chunk.name)
                    tid = chunk.id or ""
                    elapsed_s = None
                    if tid in tool_starts:
                        _, ts = tool_starts.pop(tid)
                        elapsed_s = time.monotonic() - ts
                    dur = f" ({elapsed_s:.2f}s)" if elapsed_s is not None else ""
                    if chunk.error:
                        err_short = str(chunk.error)[:180]
                        tool_errors.append(f"{tname}: {err_short}")
                        log.warning("antigravity tool_done: %s ERROR%s: %s", tname, dur, err_short)
                    else:
                        log.info("antigravity tool_done: %s ok%s", tname, dur)
                    await _invoke_callback(
                        on_event,
                        {
                            "type": "user",
                            "session_id": agent.conversation_id or init_sid,
                            "message": {
                                "content": [{
                                    "type": "tool_result",
                                    "tool_use_id": tid,
                                    "is_error": bool(chunk.error),
                                }],
                            },
                        },
                    )

            conv_id = agent.conversation_id or chat_id or ""
            try:
                usage = getattr(agent.conversation, "last_turn_usage", None)
                if usage is None:
                    usage = getattr(response, "usage_metadata", None)
                if usage is None and not chat_id:
                    usage = getattr(agent.conversation, "total_usage", None)
                if usage is not None:
                    prompt_tokens = int(getattr(usage, "prompt_token_count", None) or 0)
                    cached_tokens = int(getattr(usage, "cached_content_token_count", None) or 0)
                    output_tokens = int(getattr(usage, "candidates_token_count", None) or 0)
                    thought_tokens = int(getattr(usage, "thoughts_token_count", None) or 0)
            except Exception:
                log.debug("failed reading antigravity usage metadata", exc_info=True)
    except BaseException as exc:
        dur_s = round(time.monotonic() - t0, 2)
        _append_run_audit(workspace, {
            "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            "source": "agent",
            "model": model,
            "chat_id": conv_id or chat_id or "",
            "resumed": bool(chat_id),
            "duration_sec": dur_s,
            "tools": tool_calls_log,
            "tool_errors": tool_errors,
            "status": "cancelled" if isinstance(exc, asyncio.CancelledError) else "error",
            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
        })
        raise

    if not conv_id:
        raise AgentRunError("antigravity SDK produced no conversation_id")

    step_blocks = [
        "".join(blocks_by_step[idx])
        for idx in step_order
        if "".join(blocks_by_step[idx]).strip()
    ]
    last_block = step_blocks[-1].strip() if step_blocks else ""
    text = _collapse_silent_reply(last_block, step_blocks)
    final_text = (text or "").strip()

    # Log any durable memory updates made during this turn
    rules_after = _snapshot_rules_sizes(workspace)
    mem_updates: list[str] = []
    for fname, sz in sorted(rules_after.items()):
        old_sz = rules_before.get(fname)
        if old_sz != sz:
            mem_updates.append(f"{fname}({old_sz or 0}->{sz}B)")
            log.info("memory updated: %s (%s -> %d bytes)", fname, old_sz or 0, sz)

    from .cost_tracker import compute_cost_usd

    cost_usd = compute_cost_usd(
        model,
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
        thought_tokens=thought_tokens,
    )
    dur_s = round(time.monotonic() - t0, 2)
    tok_str = (
        f" tokens=in:{prompt_tokens}(cache:{cached_tokens})/out:{output_tokens}+th:{thought_tokens} cost=${cost_usd:.4f}"
        if (prompt_tokens or output_tokens or thought_tokens)
        else ""
    )
    mem_str = f" memory=[{', '.join(mem_updates)}]" if mem_updates else ""
    log.info(
        "antigravity done: model=%s chat_id=%s resumed=%s duration=%.2fs tools=%d %s%s%s reply_chars=%d",
        model,
        conv_id,
        bool(chat_id),
        dur_s,
        len(tool_calls_log),
        tool_calls_log,
        tok_str,
        mem_str,
        len(final_text),
    )
    _append_run_audit(workspace, {
        "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "source": "agent",
        "model": model,
        "chat_id": conv_id,
        "resumed": bool(chat_id),
        "duration_sec": dur_s,
        "tools": tool_calls_log,
        "tool_errors": tool_errors,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "thought_tokens": thought_tokens,
        "in_tokens": prompt_tokens or None,
        "out_tokens": (output_tokens + thought_tokens) or None,
        "cost_usd": cost_usd,
        "memory_updates": mem_updates,
        "reply_chars": len(final_text),
        "status": "ok",
    })
    return AgentResult(
        chat_id=conv_id,
        text=final_text,
        model=model,
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
        thought_tokens=thought_tokens,
        cost_usd=cost_usd,
    )


def _build_cursor_agent_args(
    prompt: str, *, chat_id: str | None, model: str, workspace: Path
) -> list[str]:
    args = [
        os.environ.get("CURSOR_AGENT_BIN", "cursor-agent"),
        "--print",
        "--output-format", "stream-json",
        "--model", model,
        "--approve-mcps",
        "--force",
        "--trust",
        "--workspace", str(workspace),
    ]
    if chat_id:
        args += ["--resume", chat_id]
    args.append(prompt)
    return args


def _build_claude_args(
    prompt: str, *, chat_id: str | None, model: str, workspace: Path
) -> list[str]:
    # ``--verbose`` is mandatory with ``--output-format stream-json`` in
    # ``--print`` mode (claude rejects the combo otherwise). ``--mcp-config``
    # points at the same ``.cursor/mcp.json`` the cursor-agent path reads,
    # so ``bot.mcp_setup`` stays single-source-of-truth. We deliberately do
    # NOT pass ``--add-dir`` — cwd=workspace (set by the caller) is enough,
    # and adding it again triggers "directory already added" noise.
    #
    # ``--`` BEFORE THE PROMPT IS LOAD-BEARING. ``claude --mcp-config`` is
    # variadic (eats every subsequent positional until it hits another
    # ``--flag``). Without the separator, the prompt is consumed as a second
    # MCP config path and claude exits with ``ENAMETOOLONG: name too long``
    # when it tries to open it as a file. The ``--resume <id>`` flag — when
    # present — accidentally protected us; ``chat_id=None`` runs (the first
    # message in every thread) blew up. Always emit ``--``.
    args = [
        os.environ.get("CLAUDE_AGENT_BIN", "claude"),
        "--print",
        "--output-format", "stream-json",
        "--verbose",
        "--model", model,
        "--dangerously-skip-permissions",
    ]
    mcp_config = workspace / ".cursor" / "mcp.json"
    if mcp_config.exists():
        args += ["--mcp-config", str(mcp_config)]
    if chat_id:
        args += ["--resume", chat_id]
    args += ["--", prompt]
    return args


async def spawn_agent(
    prompt: str,
    *,
    chat_id: str | None,
    model: str,
    workspace: Path,
    tool_policy: str | None = None,
) -> AgentHandle:
    """Start the configured agent CLI. ``chat_id=None`` mints a fresh chat.

    Which binary runs is controlled by the ``BOT_AGENT_CLI`` env var
    (``cursor-agent`` by default, ``claude`` on the Azure work VM). See the
    module docstring for the wire-format contract.

    ``CURSOR_AGENT_BIN`` / ``CLAUDE_AGENT_BIN`` pin a specific binary path —
    used on the Azure VM to bypass cursor-agent's silent auto-update of the
    ``~/.local/bin/cursor-agent`` symlink (a build there drops MCP tools in
    ``--print`` mode; see bot/README.md for the upstream forum thread). The
    same hook exists for ``claude`` even though Claude's installer is less
    aggressive — it's there for parity / future-proofing.

    When WORK_ONLY_MODE=1 / PERSONAL_ONLY_MODE=1, prepends a mode-specific
    system prompt to every user prompt — see ``_maybe_prepend_mode_preamble``.
    """
    cli = _selected_cli()
    if cli == "antigravity":
        log.info(
            "spawning (antigravity): model=%s chat_id=%s workspace=%s",
            model,
            chat_id or "<fresh>",
            workspace,
        )
        handle = AgentHandle(
            proc=None,
            _sdk_params={
                "prompt": prompt,
                "chat_id": chat_id,
                "model": model,
                "workspace": workspace,
                "tool_policy": tool_policy,
            },
        )
        _active_handles.add(handle)
        return handle

    full_prompt = _maybe_prepend_mode_preamble(prompt, workspace)

    if cli == "claude":
        args = _build_claude_args(
            full_prompt, chat_id=chat_id, model=model, workspace=workspace
        )
        # Pin cwd so ``claude --resume`` finds the correct project transcript
        # (Claude looks up sessions by an encoded form of cwd).
        cwd: str | None = str(workspace)
    else:
        args = _build_cursor_agent_args(
            full_prompt, chat_id=chat_id, model=model, workspace=workspace
        )
        cwd = None

    log.info("spawning (%s): %s", cli, " ".join(shlex.quote(a) for a in args))
    # asyncio.StreamReader defaults to a 64 KB per-line buffer. Both CLIs
    # emit stream-json events that can blow past that when a tool result is
    # large (e.g. a Slack search dumping a few hundred matches inline). When
    # that happens readline() raises LimitOverrunError and the run silently
    # dies. 32 MB is overkill but the buffer is only allocated as data flows,
    # so the cost of a generous cap is essentially zero.
    sub_env = None
    if tool_policy:
        from .tool_policy import overlay_mcp_env

        # Per-subprocess copy. Do not write the policy onto this process,
        # or a private chat running at the same time would inherit the lock.
        sub_env = overlay_mcp_env(dict(os.environ), tool_policy)
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,  # own process group → killpg on cancel
        limit=32 * 1024 * 1024,
        cwd=cwd,
        env=sub_env,
    )
    handle = AgentHandle(proc=proc)
    _active_handles.add(handle)
    return handle


class AgentTimeout(AgentRunError):
    """Raised when wait_agent exceeds its deadline. Caller may choose to retry."""


# Event callback signature. The callback is invoked once per parsed NDJSON
# event from cursor-agent's stdout. Either a sync `def fn(ev): ...` or an
# `async def fn(ev): ...` is accepted — the runner awaits if a coroutine is
# returned. Exceptions raised by the callback are logged + swallowed so a
# misbehaving listener can never sink the agent run.
EventHandler = Callable[[dict[str, Any]], Awaitable[None] | None]


async def _invoke_callback(cb: EventHandler | None, ev: dict[str, Any]) -> None:
    if cb is None:
        return
    try:
        ret = cb(ev)
        if asyncio.iscoroutine(ret):
            await ret
    except Exception:  # noqa: BLE001
        log.exception("on_event callback failed (ignored)")


async def wait_agent(
    handle: AgentHandle,
    timeout: float = 60 * 20,
    on_event: EventHandler | None = None,
) -> AgentResult:
    """Stream stdout NDJSON, dispatch events live, return chat_id + final text.

    Reads stdout line-by-line so callers (the Slack progress card) can show
    tool calls / assistant snippets as they happen. The previous
    `proc.communicate()` impl buffered everything until exit, which is fine
    for parsing but prevents any live UX.

    Raises AgentTimeout on deadline, AgentCancelled if Stop was clicked,
    AgentRunError on non-zero exit.
    """
    if handle._sdk_params is not None:
        if handle.cancelled:
            _active_handles.discard(handle)
            raise AgentCancelled("cancelled")
        task = asyncio.create_task(
            _run_antigravity_sdk(handle._sdk_params, on_event=on_event),
            name="antigravity-sdk-run",
        )
        handle._sdk_task = task
        try:
            return await asyncio.wait_for(task, timeout=timeout)
        except asyncio.TimeoutError:
            handle.cancel("timeout")
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            raise AgentTimeout(f"antigravity SDK timed out after {timeout}s")
        except asyncio.CancelledError:
            if handle.cancelled:
                raise AgentCancelled("cancelled")
            raise
        except AgentRunError:
            raise
        except Exception as e:  # noqa: BLE001
            if handle.cancelled:
                raise AgentCancelled("cancelled") from e
            raise AgentRunError(
                f"antigravity SDK failed: {type(e).__name__}: {e}"
            ) from e
        finally:
            _active_handles.discard(handle)
            try:
                reap_orphan_mcp_servers()
            except Exception:  # noqa: BLE001 — reaping must never fail the run
                log.exception("orphan mcp reap failed")

    proc = handle.proc
    assert proc is not None

    state: dict[str, Any] = {
        "chat_id": None,
        "model": "",
        "assistant_buf": [],
        "result_text": None,
        "is_error": False,
        "last_error": None,
    }
    stderr_buf: list[bytes] = []

    async def _drain_stderr() -> None:
        # Keep stderr drained so the pipe never fills up and blocks the child.
        if proc.stderr is None:
            return
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                return
            stderr_buf.append(chunk)

    async def _read_stdout() -> None:
        assert proc.stdout is not None
        while True:
            try:
                line = await proc.stdout.readline()
            except (asyncio.LimitOverrunError, ValueError) as e:
                # Even with a 32 MB cap a single event managed to exceed it.
                # Best-effort: skip everything up to the next newline so we
                # can keep parsing subsequent events instead of crashing the
                # whole run. The dropped event is logged so we can debug.
                log.warning("dropping oversize stream-json line: %s", e)
                while True:
                    try:
                        chunk = await proc.stdout.read(64 * 1024)
                    except (asyncio.LimitOverrunError, ValueError):
                        continue
                    if not chunk:
                        return
                    if b"\n" in chunk:
                        break
                continue
            if not line:
                return
            text = line.decode(errors="replace").strip()
            if not text or not text.startswith("{"):
                continue
            try:
                ev = json.loads(text)
            except json.JSONDecodeError:
                continue
            _ingest_event(state, ev)
            await _invoke_callback(on_event, ev)

    stderr_task = asyncio.create_task(_drain_stderr(), name="agent-stderr")
    try:
        try:
            await asyncio.wait_for(_read_stdout(), timeout=timeout)
        except asyncio.TimeoutError:
            handle.cancel("timeout")
            await proc.wait()
            raise AgentTimeout(f"agent CLI timed out after {timeout}s")

        # stdout is closed (process is finishing or finished). Drain stderr
        # and wait for exit so we have an accurate returncode.
        await proc.wait()
    finally:
        stderr_task.cancel()
        try:
            await stderr_task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        # Restart watcher counts active runs from this set. Always discard
        # here so a crash, timeout, or cancellation doesn't leave a stale
        # entry blocking the drain forever.
        _active_handles.discard(handle)
        try:
            reap_orphan_mcp_servers()
        except Exception:  # noqa: BLE001 — reaping must never fail the run
            log.exception("orphan mcp reap failed")

    if handle.cancelled:
        raise AgentCancelled("cancelled")

    if proc.returncode != 0:
        err_text = b"".join(stderr_buf).decode(errors="replace").strip()
        raise AgentRunError(
            f"agent CLI exited {proc.returncode}: {err_text[:500]}"
        )

    chat_id = state["chat_id"]
    if not chat_id:
        raise AgentRunError("agent CLI produced no session_id in stream output")

    if state["is_error"]:
        raise AgentRunError(f"agent CLI reported error: {state['last_error']}")

    # Prefer the final `type=result` text, but fall back to the accumulated
    # assistant text blocks when it's empty/blank. Both CLIs set the result
    # event's `result` field to the LAST assistant text block only. When a turn
    # ends on a tool call (e.g. the agent answers, THEN writes its channel-
    # memory file as the final action — which the WhatsApp prompt explicitly
    # tells it to do "as the LAST step"), there is no closing text block, so
    # `result` comes back as "" (an empty string, NOT None) even though the
    # real answer was already streamed in an earlier `type=assistant` text
    # block with stop_reason=tool_use. The old `is not None` check kept that
    # empty string and discarded `assistant_buf`, so the listener shipped its
    # "(empty response)" fallback. Treat blank result_text the same as missing.
    result_text = (state["result_text"] or "").strip()
    text = _collapse_silent_reply(result_text, state["assistant_buf"])
    return AgentResult(chat_id=chat_id, text=(text or "").strip(), model=state["model"])


_NOOP_BLOCK_RE = re.compile(
    r"\s*(?:SILENT|SKIP|NO[_\s-]?REPLY|NOOP|שקט|אין\s*חדש)\s*[.!]?\s*",
    re.IGNORECASE,
)


def _collapse_silent_reply(result_text: str, blocks: list[str]) -> str:
    """If the model emitted a SILENT token, that is the whole reply.

    Watches write a plan ("I'll check… then SILENT") and then a one-word
    block. Joining those blocks, or keeping the plan because it landed in
    `result`, is what posted the thinking into WhatsApp.
    """
    parts = [b for b in blocks if b and b.strip()]
    if any(_NOOP_BLOCK_RE.fullmatch(b.strip()) for b in parts) or (
        result_text and _NOOP_BLOCK_RE.fullmatch(result_text)
    ):
        return "SILENT"
    if result_text:
        return result_text
    return "".join(blocks)


def _ingest_event(state: dict[str, Any], ev: dict[str, Any]) -> None:
    """Mutate `state` based on a single parsed NDJSON event from cursor-agent.

    Kept synchronous + small so the streaming loop stays cheap.
    """
    sid = ev.get("session_id")
    if sid and not state["chat_id"]:
        state["chat_id"] = sid

    # cursor-agent emits the resolved model on the init event; sometimes
    # it shows up at top-level, sometimes nested in `message`. Grab the
    # first non-empty one we see.
    if not state["model"]:
        m = ev.get("model")
        if not m:
            msg = ev.get("message") or {}
            m = msg.get("model") if isinstance(msg, dict) else None
        if m:
            state["model"] = m

    etype = ev.get("type")
    if etype == "assistant":
        msg = ev.get("message") or {}
        for c in msg.get("content") or []:
            if c.get("type") == "text" and c.get("text"):
                state["assistant_buf"].append(c["text"])
    elif etype == "result":
        if ev.get("is_error"):
            state["is_error"] = True
            state["last_error"] = ev.get("result") or ev.get("error") or "unknown"
        else:
            state["result_text"] = ev.get("result")


async def run_agent(
    prompt: str,
    *,
    chat_id: str | None,
    model: str,
    workspace: Path,
    timeout: float = 60 * 20,
    on_event: EventHandler | None = None,
    tool_policy: str | None = None,
) -> AgentResult:
    """Fire-and-wait helper used by the scheduler (no cancel needed)."""
    handle = await spawn_agent(
        prompt,
        chat_id=chat_id,
        model=model,
        workspace=workspace,
        tool_policy=tool_policy,
    )
    return await wait_agent(handle, timeout=timeout, on_event=on_event)
