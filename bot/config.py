"""Runtime config — env vars loaded from bot/.env via python-dotenv."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from bot.secrets import populate_from_key_vault

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_env() -> None:
    # 1. bot/.env (local dev) — present on Mac, may be absent on the VM where
    #    /etc/uri-assistant.env is loaded by systemd before the process starts.
    env_path = REPO_ROOT / "bot" / ".env"
    if env_path.exists():
        load_dotenv(env_path)
    # 2. Azure Key Vault — no-op unless BOT_USE_KEY_VAULT=1 (set on the VM).
    populate_from_key_vault()


@dataclass(frozen=True)
class Config:
    # Slack app tokens (Socket Mode)
    slack_bot_token: str       # xoxb-...
    slack_app_token: str       # xapp-... (Socket Mode connection)
    slack_signing_secret: str  # required for Bolt
    # User token — NOT used by this process; stamped into mcp.json for the
    # slack-personal MCP so cursor-agent can act as User.
    slack_user_token: str      # xoxp-...
    slack_channel_id: str
    # Allowlist of Slack user IDs that can talk to the bot. Anyone else is
    # silently ignored (logged, never responded to). MUST be non-empty —
    # startup fails otherwise, so the bot can never be wide-open.
    allowed_user_ids: frozenset[str]
    gemini_model: str
    # Cheaper / faster model used by bot.model_router for "easy" asks
    # (calendar/gmail summaries, lookups, short questions). DEEP asks
    # (coding, planning, anything matching the router's deep heuristics)
    # keep using ``gemini_model``.
    gemini_model_fast: str
    data_dir: Path
    workspace: Path
    log_level: str
    # WhatsApp listener — `whatsapp_group_jid` is the FIRST configured group
    # (back-compat for single-group callers); the full list lives in
    # `whatsapp_groups` below. An empty list disables the loop entirely.
    # `whatsapp_messages_db` is the path to the bridge's SQLite store
    # (read-only, populated by the whatsapp-bridge.service Go process).
    whatsapp_group_jid: str
    whatsapp_trigger: str
    whatsapp_poll_interval_sec: float
    whatsapp_session_ttl_hours: float
    # When a fresh cursor-agent session is minted (TTL expired, manual reset,
    # or first ever message in a chat), prepend this many hours of recent
    # group conversation to the prompt so the agent isn't dropped into the
    # chat cold. Set to 0 to disable bootstrapping. The bridge persists every
    # incoming message locally, so this is "free" context recovery.
    whatsapp_session_bootstrap_hours: float
    # Hard cap on how many chars of bootstrap transcript get prepended to a
    # fresh-session prompt. Trimmed from the oldest end. ~20k chars ≈ 5-7k
    # tokens, comfortably under any context window we'd hit.
    whatsapp_session_bootstrap_max_chars: int
    # If set, only this Slack user ID may trigger the assistant (DM or @mention).
    # Empty = legacy: any BOT_ALLOWED_USERS member may trigger. Set to your own
    # U… id so colleagues in the allowlist (e.g. Stop button) cannot drive runs.
    slack_owner_user_id: str
    # Optional phone-number -> display-name map used when rendering the
    # bootstrap transcript. Without it, non-User senders show up as their raw
    # WhatsApp lid (e.g. "123456789012345"). Format: "phone=Name,phone=Name".
    whatsapp_sender_names: dict[str, str]
    whatsapp_messages_db: Path
    whatsapp_bridge_url: str
    whatsapp_first_run_lookback_hours: float
    # GitHub PR auto-approve (bot.github_auto_approve). Empty token disables
    # the trigger entirely. Allowlist is the set of `owner/repo` strings that
    # may be auto-approved when posted as PR links in `auto_approve_channel_id`.
    # `auto_approve_channel_id` defaults to `slack_channel_id` for backwards
    # compat but can be overridden via GITHUB_AUTO_APPROVE_CHANNEL to a
    # dedicated channel (e.g. #uri-auto-approve).
    github_bot_gh_token: str
    auto_approve_repos: frozenset[str]
    auto_approve_channel_id: str
    # How often the re-approve sweep runs (bot.auto_approve_sweeper).
    # Branch protection auto-dismisses bot_gh's approval on every new
    # push, so we re-check tracked PRs on a timer. Set to 0 to disable
    # the sweep entirely (the message-triggered approve still works).
    auto_approve_sweep_interval_sec: float
    slack_workspace_subdomain: str
    # Which CLI to spawn per request: ``cursor-agent`` (Kamatera personal box,
    # default) or ``claude`` (Azure work box). Both consume an effectively
    # identical stream-json wire format, so ``bot/agent_runner.py`` just
    # branches on the binary + flag shape. Set via the ``BOT_AGENT_CLI`` env
    # var in ``/etc/uri-assistant.env``. When set to ``claude``, the model
    # defaults in ``load_config`` switch too — the cursor-agent name
    # ``claude-opus-4-7-thinking-max`` is not a valid Claude CLI model id.
    # Default placed at the end of the dataclass so existing Config(...)
    # call sites (notably the unit tests) keep working without churn.
    agent_cli: str = "cursor-agent"
    # All WhatsApp groups this deployment listens on. Each entry is either a
    # JID ('…@g.us') or a group *name* resolved to a JID at runtime against the
    # bridge's `chats` table (renames keep the same JID but the bridge's cached
    # name lags, so names are re-resolved each poll until they appear). Empty
    # disables the listener. `whatsapp_group_jid` above stays as the first
    # entry for the handful of single-group callers (e.g. the requeue script).
    whatsapp_groups: tuple[str, ...] = ()
    # Optional explicit channel label per group identifier (from `id=label` in
    # WHATSAPP_GROUPS) — names the per-channel memory file. Empty → derived from
    # the resolved group name.
    whatsapp_group_labels: dict[str, str] = field(default_factory=dict)
    # Only the user's own messages (bridge is_from_me=1) may wake the bot. Others
    # writing the trigger word in a shared chat stay silent. Default on.
    whatsapp_owner_only: bool = True
    # Groups where owner_only does not apply. Personal box: עוזר אישי, so Partner
    # can wake the bot there. Everywhere else stays User-only.
    whatsapp_owner_except_groups: frozenset[str] = field(default_factory=frozenset)
    # Also watch EVERY chat (DMs + other groups) for User typing the trigger
    # word, not just WHATSAPP_GROUPS. Auto voice/media still only in the
    # configured groups. Default off; personal box turns this on in .env.
    whatsapp_listen_all: bool = False
    # JIDs never woken by listen-all (e.g. the work assistant group on the
    # personal box). Comma-separated.
    whatsapp_exclude_groups: frozenset[str] = field(default_factory=frozenset)
    # Per-channel + global persistent memory ("channel rules"). Dir of markdown
    # files the bot injects into every prompt and the agent updates inline so
    # memory survives session drops. See bot/channel_memory.py + AGENTS.md.
    rules_dir: Path = Path("bot/data/rules")
    # If true, run a cheap fast-model post-turn pass to maintain the rules as a
    # reliability backstop to inline updating. Off by default.
    whatsapp_memory_reflection: bool = False
    # External tool paths, resolved per-box (env override → on-disk candidate →
    # canonical). The bot shells out to these venvs for voice; they also get
    # exported into the agent subprocess env so the TTS skill is box-agnostic.
    transcribe_python: Path = Path("/opt/assistant/.venv-whisper/bin/python")
    transcribe_script: Path = Path("/opt/assistant/scripts/transcribe_audio.py")
    tts_python: Path = Path("/opt/assistant/.venv-tts/bin/python")
    tts_script: Path = Path("/opt/assistant/scripts/text_to_speech.py")
    # WhatsApp group JIDs where the model may use only the shared Tasks tools.
    # Matched by JID, same as WHATSAPP_OWNER_EXCEPT_GROUPS. The owner's private
    # group is not listed here and keeps the full tool set.
    whatsapp_tasks_only_groups: frozenset[str] = field(default_factory=frozenset)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "bot.sqlite3"

    @property
    def cursor_model(self) -> str:
        """Legacy alias for ``gemini_model``."""
        return self.gemini_model

    @property
    def cursor_model_fast(self) -> str:
        """Legacy alias for ``gemini_model_fast``."""
        return self.gemini_model_fast


def _required(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required env var: {name}")
    return val


def _parse_sender_names(raw: str) -> dict[str, str]:
    """Parse 'phone=Name,phone=Name' into a dict.

    Empty entries and entries without '=' are silently skipped — this is
    purely cosmetic, a malformed value should never crash the bot. Whitespace
    is trimmed from both sides of each pair.
    """
    out: dict[str, str] = {}
    for part in (raw or "").split(","):
        part = part.strip()
        if not part or "=" not in part:
            continue
        phone, _, name = part.partition("=")
        phone, name = phone.strip(), name.strip()
        if phone and name:
            out[phone] = name
    return out


def _parse_group_specs(raw_groups: str, legacy_single: str) -> tuple[str, ...]:
    """Parse the configured WhatsApp groups into a tuple of identifiers.

    Each entry is `identifier` or `identifier=label`, where identifier is a JID
    (contains '@', e.g. '1203...@g.us') or a group *name* (e.g. 'עוזר אישי -
    כסף') resolved to a JID at runtime against the bridge's `chats` table. The
    optional `=label` (parsed separately by `_parse_group_labels`) sets the
    channel-memory filename; it is stripped here. `WHATSAPP_GROUPS` is split on
    commas and newlines; empty falls back to the legacy single
    `WHATSAPP_GROUP_JID`. Group names and labels must not contain commas or '='.
    """
    source = raw_groups if (raw_groups or "").strip() else (legacy_single or "")
    out: list[str] = []
    for part in source.replace("\n", ",").split(","):
        ident = part.split("=", 1)[0].strip()
        if ident and ident not in out:
            out.append(ident)
    return tuple(out)


def _parse_group_labels(raw_groups: str) -> dict[str, str]:
    """Map group identifier -> explicit channel label from `identifier=label`
    entries in WHATSAPP_GROUPS. Used to name the per-channel memory file
    (e.g. '120...@g.us=כסף' -> כסף.md) so a pinned-by-JID group still gets a
    friendly, stable filename. Entries without '=label' are omitted (the
    listener then derives a label from the resolved group name)."""
    out: dict[str, str] = {}
    for part in (raw_groups or "").replace("\n", ",").split(","):
        if "=" not in part:
            continue
        ident, _, label = part.partition("=")
        ident, label = ident.strip(), label.strip()
        if ident and label:
            out[ident] = label
    return out


def _resolve_tool_path(env_name: str, candidates: list[Path]) -> Path:
    """Resolve an external tool path: explicit env override wins, else the
    first candidate that exists on disk, else the first candidate (so the
    caller's existence check logs the canonical path it expected).

    Lets the same code work whether the repo lives at /opt/assistant (the
    Azure box) or a different prefix (the Kamatera box) without hardcoding."""
    override = os.environ.get(env_name, "").strip()
    if override:
        return Path(override)
    for cand in candidates:
        if cand.exists():
            return cand
    return candidates[0]


def load_config() -> Config:
    _load_env()
    data_dir = Path(os.environ.get("BOT_DATA_DIR", "bot/data"))
    if not data_dir.is_absolute():
        data_dir = REPO_ROOT / data_dir
    data_dir.mkdir(parents=True, exist_ok=True)

    workspace = Path(os.environ.get("BOT_WORKSPACE", "."))
    if not workspace.is_absolute():
        workspace = REPO_ROOT / workspace

    # Slack is optional — on the WhatsApp-only personal box (bot.whatsapp_only)
    # all SLACK_* may be empty. The full bot (python -m bot) enforces presence
    # itself when it imports slack_bolt.
    allowed_raw = os.environ.get("BOT_ALLOWED_USERS", "").strip()
    allowed = frozenset(
        uid.strip() for uid in allowed_raw.split(",") if uid.strip()
    )

    # BOT_AGENT_CLI picks the subprocess the bot spawns per request. The two
    # deployments diverge here: the Azure work box runs `claude` (Anthropic's
    # CLI, authed against the user's work plan); the Kamatera personal box keeps
    # using `cursor-agent` (authed against the personal Cursor key). Both
    # emit a near-identical stream-json wire format so the rest of the
    # pipeline is unchanged. Model defaults below adjust so the bot doesn't
    # have to set CURSOR_MODEL/CURSOR_MODEL_FAST per box just to make the
    # right names land — the cursor-agent name `claude-opus-4-7-thinking-max`
    # is not a valid Claude CLI model id and vice-versa.
    agent_cli = (
        os.environ.get("BOT_AGENT_CLI", "").strip().lower() or "cursor-agent"
    )
    if agent_cli == "claude":
        default_deep_model = "claude-opus-4-7"
        default_fast_model = "claude-sonnet-4-6"
    elif agent_cli in {"antigravity", "antigravity-sdk", "agy"}:
        default_deep_model = "gemini-4-neon:high"
        default_fast_model = "gemini-4-neon:medium"
    else:
        default_deep_model = "claude-opus-4-7-thinking-max"
        default_fast_model = "claude-4.6-sonnet-medium"

    # WhatsApp groups: prefer the multi-group WHATSAPP_GROUPS list, else fall
    # back to the legacy single WHATSAPP_GROUP_JID (default = the original
    # 'עוזר אישי' group). `whatsapp_group_jid` keeps the first entry for the
    # few single-group callers.
    groups = _parse_group_specs(
        os.environ.get("WHATSAPP_GROUPS", ""),
        os.environ.get("WHATSAPP_GROUP_JID", ""),
    )
    group_labels = _parse_group_labels(os.environ.get("WHATSAPP_GROUPS", ""))
    first_group = groups[0] if groups else ""

    rules_dir = Path(os.environ.get("BOT_RULES_DIR", "")) if os.environ.get(
        "BOT_RULES_DIR", ""
    ).strip() else (data_dir / "rules")
    if not rules_dir.is_absolute():
        rules_dir = REPO_ROOT / rules_dir
    memory_reflection = os.environ.get(
        "WHATSAPP_MEMORY_REFLECTION", ""
    ).strip().lower() in {"1", "true", "yes", "on"}

    transcribe_python = _resolve_tool_path(
        "UA_TRANSCRIBE_PYTHON",
        [
            Path("/opt/assistant/.venv-whisper/bin/python"),
            REPO_ROOT / ".venv-whisper" / "bin" / "python",
        ],
    )
    transcribe_script = _resolve_tool_path(
        "UA_TRANSCRIBE_SCRIPT",
        [
            Path("/opt/assistant/scripts/transcribe_audio.py"),
            REPO_ROOT / "scripts" / "transcribe_audio.py",
        ],
    )
    tts_python = _resolve_tool_path(
        "UA_TTS_PYTHON",
        [
            Path("/opt/assistant/.venv-tts/bin/python"),
            REPO_ROOT / ".venv-tts" / "bin" / "python",
        ],
    )
    tts_script = _resolve_tool_path(
        "UA_TTS_SCRIPT",
        [
            Path("/opt/assistant/scripts/text_to_speech.py"),
            REPO_ROOT / "scripts" / "text_to_speech.py",
        ],
    )
    # Export the resolved paths so every agent subprocess (and the shell it
    # runs the text-to-speech skill in, and the self-MCP) inherits box-correct
    # values without re-resolving. setdefault preserves any explicit override.
    os.environ.setdefault("UA_TRANSCRIBE_PYTHON", str(transcribe_python))
    os.environ.setdefault("UA_TRANSCRIBE_SCRIPT", str(transcribe_script))
    os.environ.setdefault("UA_TTS_PYTHON", str(tts_python))
    os.environ.setdefault("UA_TTS_SCRIPT", str(tts_script))

    return Config(
        slack_bot_token=os.environ.get("SLACK_BOT_TOKEN", "").strip(),
        slack_app_token=os.environ.get("SLACK_APP_TOKEN", "").strip(),
        slack_signing_secret=os.environ.get("SLACK_SIGNING_SECRET", "").strip(),
        slack_user_token=os.environ.get("SLACK_USER_TOKEN", "").strip(),
        slack_channel_id=os.environ.get("SLACK_CHANNEL_ID", "").strip(),
        allowed_user_ids=allowed,
        # Primary deep/fast Gemini models (GEMINI_MODEL / GEMINI_MODEL_FAST in
        # /etc/uri-assistant.env; falls back to legacy CURSOR_MODEL* names).
        gemini_model=(
            os.environ.get("GEMINI_MODEL", "").strip()
            or os.environ.get("CURSOR_MODEL", "").strip()
            or default_deep_model
        ),
        gemini_model_fast=(
            os.environ.get("GEMINI_MODEL_FAST", "").strip()
            or os.environ.get("CURSOR_MODEL_FAST", "").strip()
            or default_fast_model
        ),
        agent_cli=agent_cli,
        data_dir=data_dir,
        workspace=workspace,
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        # Default JID = the 'עוזר אישי' WhatsApp group on the user's account. Set
        # WHATSAPP_GROUP_JID="" in env to disable the listener entirely.
        whatsapp_group_jid=first_group,
        whatsapp_groups=groups,
        whatsapp_group_labels=group_labels,
        whatsapp_owner_only=os.environ.get(
            "WHATSAPP_OWNER_ONLY", "1"
        ).strip().lower() not in {"0", "false", "no", "off"},
        whatsapp_owner_except_groups=frozenset(
            j.strip()
            for j in os.environ.get("WHATSAPP_OWNER_EXCEPT_GROUPS", "").replace(
                "\n", ","
            ).split(",")
            if j.strip()
        ),
        whatsapp_listen_all=os.environ.get(
            "WHATSAPP_LISTEN_ALL", ""
        ).strip().lower() in {"1", "true", "yes", "on"},
        whatsapp_exclude_groups=frozenset(
            j.strip()
            for j in os.environ.get("WHATSAPP_EXCLUDE_GROUPS", "").replace(
                "\n", ","
            ).split(",")
            if j.strip()
        ),
        rules_dir=rules_dir,
        whatsapp_memory_reflection=memory_reflection,
        transcribe_python=transcribe_python,
        transcribe_script=transcribe_script,
        tts_python=tts_python,
        tts_script=tts_script,
        whatsapp_tasks_only_groups=frozenset(
            j.strip()
            for j in os.environ.get("WHATSAPP_TASKS_ONLY_GROUPS", "").replace(
                "\n", ","
            ).split(",")
            if j.strip()
        ),
        whatsapp_trigger=os.environ.get("WHATSAPP_TRIGGER", "עוזרי"),
        whatsapp_poll_interval_sec=float(
            os.environ.get("WHATSAPP_POLL_INTERVAL_SEC", "30")
        ),
        whatsapp_session_ttl_hours=float(
            os.environ.get("WHATSAPP_SESSION_TTL_HOURS", "48")
        ),
        whatsapp_session_bootstrap_hours=float(
            os.environ.get("WHATSAPP_SESSION_BOOTSTRAP_HOURS", "8")
        ),
        whatsapp_session_bootstrap_max_chars=int(
            os.environ.get("WHATSAPP_SESSION_BOOTSTRAP_MAX_CHARS", "6000")
        ),
        slack_owner_user_id=os.environ.get("BOT_OWNER_SLACK_USER_ID", "").strip(),
        whatsapp_sender_names=_parse_sender_names(
            os.environ.get("WHATSAPP_SENDER_NAMES", "")
        ),
        whatsapp_messages_db=Path(os.environ.get(
            "WHATSAPP_MESSAGES_DB",
            str(Path.home() / "tools/whatsapp-mcp/whatsapp-bridge/store/messages.db"),
        )),
        whatsapp_bridge_url=os.environ.get(
            "WHATSAPP_BRIDGE_URL", "http://localhost:8080/api"
        ).rstrip("/"),
        whatsapp_first_run_lookback_hours=float(
            os.environ.get("WHATSAPP_FIRST_RUN_LOOKBACK_HOURS", "1")
        ),
        github_bot_gh_token=os.environ.get("GITHUB_BOT_GH_TOKEN", "").strip(),
        # Comma-separated `owner/repo` allowlist. Default = the only repo User
        # explicitly opted into auto-approval for. Add more by setting
        # GITHUB_AUTO_APPROVE_REPOS in env.
        auto_approve_repos=frozenset(
            r.strip().lower()
            for r in os.environ.get(
                "GITHUB_AUTO_APPROVE_REPOS", "your-org/your-repo"
            ).split(",")
            if r.strip()
        ),
        auto_approve_channel_id=os.environ.get(
            "GITHUB_AUTO_APPROVE_CHANNEL",
            # default: fall back to the main bot channel for backwards compat
            os.environ.get("SLACK_CHANNEL_ID", ""),
        ).strip(),
        auto_approve_sweep_interval_sec=float(
            os.environ.get("GITHUB_AUTO_APPROVE_SWEEP_INTERVAL_SEC", "180")
        ),
        slack_workspace_subdomain=os.environ.get(
            "SLACK_WORKSPACE_SUBDOMAIN", "your-workspace"
        ).strip(),
    )


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # Third-party loggers are very chatty at DEBUG — clamp them so our own
    # DEBUG stays readable. Bump to DEBUG manually if you need HTTP traces.
    for noisy in (
        "httpcore",
        "httpx",
        "apscheduler.scheduler",
        "apscheduler.executors.default",
        "slack_bolt.AsyncApp",
        "slack_sdk.socket_mode.aiohttp",
        "slack_sdk.web.async_base_client",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)
