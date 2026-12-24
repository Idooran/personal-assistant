"""Idempotently ensure cursor-agent-facing MCPs are registered in .cursor/mcp.json.

cursor-agent loads every server in `.cursor/mcp.json` into the prompt. That
file therefore lists only `uri-assistant-self` (schedule, snooze) and
`mcp-gateway`. Every other server is written to `.cursor/mcp-catalog.json`.
The model sees the server names in one line, then calls `mcp_load` or
`mcp_call`, and the gateway starts that one process.

Managed entries (rendered when the relevant env var or credential file is
present, skipped otherwise):

- `uri-assistant-self`     - our own stdio server (scheduling tools).
- `slack-assistant`        - korotovsky/slack-mcp-server with the bot xoxb token.
- `slack-personal`         - same, but the user's user xoxp token.
- `notion`                 - @notionhq/notion-mcp-server, NOTION_TOKEN.
- `github`                 - github/github-mcp-server binary. Token sourced
                              from GITHUB_BOT_GH_TOKEN (Island/your-org
                              access via the user's `bot_gh` GH user) when set,
                              else GITHUB_PERSONAL_ACCESS_TOKEN (urh fallback,
                              kept for local Mac dev). The binary itself only
                              knows GITHUB_PERSONAL_ACCESS_TOKEN, so we always
                              pass the chosen token under that env var name.
- `gmail-personal`         - @gongrzhe/server-gmail-autoauth-mcp, default ~/.gmail-mcp/.
- `gmail-work`             - same, but custom GMAIL_OAUTH_PATH / GMAIL_CREDENTIALS_PATH.
- `gmail-noa`              - same, partner's personal Gmail (~/.gmail-mcp-noa/).
- `google-calendar`        - @cocal/google-calendar-mcp, two-account.
- `whatsapp`               - local Python MCP at ~/tools/whatsapp-mcp/whatsapp-mcp-server,
                              talks to a long-running Go bridge (whatsapp-bridge.service).

We deliberately do NOT expose the Slack app/signing tokens to cursor-agent -
the bot process owns Socket Mode.

Work-only mode
--------------
When the env var ``WORK_ONLY_MODE`` is truthy (``1``/``true``/``yes``), this
module enforces a strict allow-list: only the MCPs in ``_WORK_ONLY_ALLOWED``
are kept in ``.cursor/mcp.json``. Personal-only entries that snuck in via a
manual edit or a previous bot version (``gmail-personal``, ``gmail-noa``,
``finance``, ``ontopo``, ``google-maps``, ``flights``, ``airbnb``, ``hotels``,
``ordernet``, ...) are actively pruned on every startup. WhatsApp stays in the
allow-list because User uses it to message the assistant about work topics.

This is the canonical defence-in-depth for the work-only VM ``uris-assistant``:
even if a personal credential file accidentally lands on disk, the corresponding
MCP entry will be removed before cursor-agent ever sees it.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
from pathlib import Path

log = logging.getLogger(__name__)

SELF_MCP_NAME = "uri-assistant-self"
GATEWAY_MCP_NAME = "mcp-gateway"
SLACK_ASSISTANT_MCP_NAME = "slack-assistant"
SLACK_PERSONAL_MCP_NAME = "slack-personal"

# Names this module knows how to render. A server already in mcp.json whose
# name is not here (shufersal, maccabi, ...) is kept in the lazy catalog.
# The gateway itself is never a catalog entry.
MANAGED_MCP_NAMES: frozenset[str] = frozenset({
    SELF_MCP_NAME,
    GATEWAY_MCP_NAME,
    SLACK_ASSISTANT_MCP_NAME,
    SLACK_PERSONAL_MCP_NAME,
    "notion",
    "notion-personal",
    "github",
    "gmail-personal",
    "gmail-work",
    "gmail-noa",
    "google-calendar",
    "whatsapp",
    "flights",
    "hotels",
    "airbnb",
    "google-maps",
    "ontopo",
    "aliexpress",
    "eran-organic",
    "iherb",
    "ordernet",
    "wolt",
})

# One short clause for the system prompt. Not tool schemas.
MCP_BLURBS: dict[str, str] = {
    "aliexpress": "search and cart",
    "eran-organic": "Eran Organic produce",
    "iherb": "iHerb search, Israel only",
    "wolt": "grocery search and order",
    "gmail-personal": "the user's mail",
    "gmail-noa": "partner's mail",
    "gmail-work": "work mail",
    "google-calendar": "calendar",
    "google-maps": "maps",
    "notion": "work Notion",
    "notion-personal": "personal Notion",
    "github": "GitHub",
    "whatsapp": "WhatsApp",
    "flights": "flights",
    "hotels": "hotels",
    "airbnb": "Airbnb",
    "ontopo": "restaurants",
    "ordernet": "broker, read-only",
    "shufersal": "Shufersal groceries",
    "maccabi": "Maccabi health",
    "finance": "credit cards",
    "uri-finance": "credit cards",
    "swiftness": "pension",
    "slack-assistant": "#uri-assistant",
    "slack-personal": "Slack canvas",
}

# When WORK_ONLY_MODE is set, these are the only MCP names allowed in
# .cursor/mcp.json. Anything else found in the file at startup gets pruned.
# `slack-personal` stays despite the name because it's the user's xoxp on the
# Island work Slack workspace (used by bot.slack_triage for the Canvas API).
# `whatsapp` stays so User can message the assistant about work via WhatsApp.
_WORK_ONLY_ALLOWED: frozenset[str] = frozenset({
    SELF_MCP_NAME,
    SLACK_ASSISTANT_MCP_NAME,
    SLACK_PERSONAL_MCP_NAME,
    "notion",
    "github",
    "gmail-work",
    "google-calendar",
    "whatsapp",
})


def _is_work_only_mode() -> bool:
    return os.environ.get("WORK_ONLY_MODE", "").strip().lower() in {"1", "true", "yes", "on"}


def _resolve_github_mcp_command() -> str:
    """Find the github-mcp-server binary. Brew on Mac, /usr/local/bin/ on VM."""
    explicit = os.environ.get("GITHUB_MCP_SERVER_BIN", "").strip()
    if explicit:
        return explicit
    found = shutil.which("github-mcp-server")
    if found:
        return found
    return "github-mcp-server"


def ensure_mcps(
    workspace: Path,
    *,
    bot_token: str | None = None,
    user_token: str | None = None,
) -> None:
    mcp_path = workspace / ".cursor" / "mcp.json"
    mcp_path.parent.mkdir(parents=True, exist_ok=True)

    if mcp_path.exists():
        try:
            json.loads(mcp_path.read_text() or "{}")
        except json.JSONDecodeError as e:
            log.error("existing mcp.json is invalid JSON: %s - refusing to overwrite", e)
            raise

    home = Path(os.path.expanduser("~"))
    work_only = _is_work_only_mode()

    desired: dict[str, dict] = {
        SELF_MCP_NAME: {
            "command": sys.executable,
            "args": ["-m", "bot.self_mcp"],
            "env": {
                "BOT_DATA_DIR": os.environ.get("BOT_DATA_DIR", "bot/data"),
            },
        },
    }

    if bot_token:
        desired[SLACK_ASSISTANT_MCP_NAME] = {
            "command": "npx",
            "args": ["-y", "slack-mcp-server@latest"],
            "env": {
                "SLACK_MCP_XOXB_TOKEN": bot_token,
            },
        }
    if user_token:
        desired[SLACK_PERSONAL_MCP_NAME] = {
            "command": "npx",
            "args": ["-y", "slack-mcp-server@latest"],
            "env": {
                "SLACK_MCP_XOXP_TOKEN": user_token,
            },
        }

    notion_token = os.environ.get("NOTION_TOKEN", "").strip()
    if notion_token:
        desired["notion"] = {
            "command": "npx",
            "args": ["-y", "@notionhq/notion-mcp-server"],
            "env": {"NOTION_TOKEN": notion_token},
        }

    # Personal workspace ("Partner and the user's notion"). Separate env var so a
    # work box that only has NOTION_TOKEN cannot pick this up, and work-only
    # mode never registers it.
    personal_notion = os.environ.get("NOTION_PERSONAL_TOKEN", "").strip()
    if personal_notion and not work_only:
        desired["notion-personal"] = {
            "command": "npx",
            "args": ["-y", "@notionhq/notion-mcp-server"],
            "env": {"NOTION_TOKEN": personal_notion},
        }

    # Prefer the bot_gh token (Island/your-org access). Falls back to
    # GITHUB_PERSONAL_ACCESS_TOKEN (urh) for local dev convenience. The
    # github-mcp-server binary itself only reads GITHUB_PERSONAL_ACCESS_TOKEN,
    # so we always pass the chosen token under that env var name.
    github_pat = (
        os.environ.get("GITHUB_BOT_GH_TOKEN", "").strip()
        or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN", "").strip()
    )
    if github_pat:
        desired["github"] = {
            "command": _resolve_github_mcp_command(),
            "args": ["stdio"],
            "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": github_pat},
        }

    # Gmail (personal) - uses the package's defaults under ~/.gmail-mcp/.
    # Only register if both OAuth client + minted credentials are present -
    # otherwise the MCP would prompt for an interactive auth flow at every
    # cursor-agent spawn. Skipped entirely in work-only mode regardless of
    # what's on disk (defence in depth - the disk dir should already be gone).
    if not work_only:
        gmail_personal_dir = home / ".gmail-mcp"
        if (gmail_personal_dir / "gcp-oauth.keys.json").exists() and (
            gmail_personal_dir / "credentials.json"
        ).exists():
            desired["gmail-personal"] = {
                "command": "npx",
                "args": ["-y", "@gongrzhe/server-gmail-autoauth-mcp"],
            }

    gmail_work_dir = Path(os.environ.get("GMAIL_WORK_DIR", str(home / ".gmail-mcp-work")))
    if (gmail_work_dir / "gcp-oauth.keys.json").exists() and (
        gmail_work_dir / "credentials.json"
    ).exists():
        desired["gmail-work"] = {
            "command": "npx",
            "args": ["-y", "@gongrzhe/server-gmail-autoauth-mcp"],
            "env": {
                "GMAIL_OAUTH_PATH": str(gmail_work_dir / "gcp-oauth.keys.json"),
                "GMAIL_CREDENTIALS_PATH": str(gmail_work_dir / "credentials.json"),
            },
        }

    # Gmail (Partner) - personal account, never rendered in work-only mode.
    if not work_only:
        gmail_noa_dir = Path(os.environ.get("GMAIL_NOA_DIR", str(home / ".gmail-mcp-noa")))
        if (gmail_noa_dir / "gcp-oauth.keys.json").exists() and (
            gmail_noa_dir / "credentials.json"
        ).exists():
            desired["gmail-noa"] = {
                "command": "npx",
                "args": ["-y", "@gongrzhe/server-gmail-autoauth-mcp"],
                "env": {
                    "GMAIL_OAUTH_PATH": str(gmail_noa_dir / "gcp-oauth.keys.json"),
                    "GMAIL_CREDENTIALS_PATH": str(gmail_noa_dir / "credentials.json"),
                },
            }

    gcal_creds = Path(
        os.environ.get("GOOGLE_OAUTH_CREDENTIALS", str(home / "google-calendar-credentials.json"))
    )
    if gcal_creds.exists():
        desired["google-calendar"] = {
            "command": "npx",
            "args": ["-y", "@cocal/google-calendar-mcp"],
            "env": {"GOOGLE_OAUTH_CREDENTIALS": str(gcal_creds)},
        }

    # WhatsApp - local Python MCP that talks to the Go bridge over HTTP+SQLite.
    # Register only if the MCP source dir + the bridge's whatsapp.db (proof of
    # successful pairing) both exist. Stays in work-only mode (User messages the
    # bot about work via WhatsApp).
    whatsapp_dir = Path(os.environ.get("WHATSAPP_MCP_DIR", str(home / "tools/whatsapp-mcp/whatsapp-mcp-server")))
    whatsapp_store = Path(os.environ.get("WHATSAPP_BRIDGE_STORE", str(home / "tools/whatsapp-mcp/whatsapp-bridge/store/whatsapp.db")))
    uv_bin = shutil.which("uv")
    if not uv_bin and (home / ".local/bin/uv").exists():
        uv_bin = str(home / ".local/bin/uv")
    if (whatsapp_dir / "main.py").exists() and whatsapp_store.exists():
        if uv_bin:
            desired["whatsapp"] = {
                "command": uv_bin,
                "args": ["--directory", str(whatsapp_dir), "run", "main.py"],
            }
        else:
            # Prefer a working local venv if present, else the bot's own Python
            # (which already has `mcp`, `requests`, `httpx`).
            wa_venv_py = whatsapp_dir / ".venv" / "bin" / "python"
            wa_py = str(wa_venv_py) if wa_venv_py.exists() else sys.executable
            desired["whatsapp"] = {
                "command": wa_py,
                "args": [str(whatsapp_dir / "main.py")],
                "cwd": str(whatsapp_dir),
                "env": {"PYTHONPATH": str(whatsapp_dir)},
            }

    # Travel search. Personal box only. Pins are reviewed versions, not
    # @latest: LetsFG's newer releases add booking, and trvl's license is
    # noncommercial. Maps stays off until GOOGLE_MAPS_API_KEY is in the env
    # (the key is billed; an empty entry would fail every agent spawn).
    if not work_only:
        desired["flights"] = {
            "command": "npx",
            "args": ["-y", "letsfg-mcp@2026.5.55"],
        }
        desired["hotels"] = {
            "command": "npx",
            "args": ["-y", "trvl-mcp@1.10.0"],
        }
        maps_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
        if maps_key:
            desired["google-maps"] = {
                "command": "npx",
                "args": ["-y", "@cablate/mcp-google-map@0.0.69", "--stdio"],
                "env": {
                    "GOOGLE_MAPS_API_KEY": maps_key,
                    "GOOGLE_MAPS_ENABLED_TOOLS": (
                        "maps_geocode,maps_search_places,maps_place_details,"
                        "maps_directions,maps_distance_matrix"
                    ),
                },
            }
        ontopo_dir = Path(os.environ.get("ONTOPO_MCP_DIR", str(home / "tools/ontopo-mcp")))
        ontopo_entry = ontopo_dir / "src" / "index.js"
        node_bin = shutil.which("node") or "/usr/bin/node"
        if ontopo_entry.exists():
            desired["ontopo"] = {
                "command": node_bin,
                "args": [str(ontopo_entry)],
            }
        aliexpress_mod = workspace / "bot" / "aliexpress_mcp.py"
        if aliexpress_mod.exists():
            desired["aliexpress"] = {
                "command": sys.executable,
                "args": ["-m", "bot.aliexpress_mcp"],
            }
        iherb_mod = workspace / "bot" / "iherb_mcp.py"
        if iherb_mod.exists():
            desired["iherb"] = {
                "command": sys.executable,
                "args": ["-m", "bot.iherb_mcp"],
            }
        # Personal produce shop. Registered only when both credentials are
        # set, and never in work-only mode (this block) or the tasks-only
        # allow-list. The child does not inherit the service environment, so
        # the mode-600 catalog entry carries just these values.
        eran_email = os.environ.get("ERAN_ORGANIC_EMAIL", "").strip()
        eran_password = os.environ.get("ERAN_ORGANIC_PASSWORD", "").strip()
        eran_mod = workspace / "bot" / "eran_organic" / "__main__.py"
        if eran_email and eran_password and eran_mod.exists():
            desired["eran-organic"] = {
                "command": sys.executable,
                "args": ["-m", "bot.eran_organic"],
                "env": {
                    "ERAN_ORGANIC_EMAIL": eran_email,
                    "ERAN_ORGANIC_PASSWORD": eran_password,
                    "ERAN_ORGANIC_COOKIE_FILE": os.environ.get(
                        "ERAN_ORGANIC_COOKIE_FILE",
                        "/srv/secure/bot/eran-organic/cookies.json",
                    ),
                },
            }
        wolt_order = Path(os.environ.get(
            "WOLT_ORDER_MCP_DIR",
            str(home / "ai/personal/wolt-mcp"),
        ))
        if (wolt_order / "src" / "wolt_order_mcp" / "__main__.py").exists():
            wolt_env = {"PYTHONPATH": str(wolt_order / "src")}
            for key in (
                "WOLT_LAT", "WOLT_LON", "WOLT_EMAIL", "WOLT_PASSWORD_FILE",
                "WOLT_SESSION_PATH", "WOLT_LOGIN_METHOD", "WOLT_BROWSER_STATE",
                "WOLT_CHECKOUT_URL", "CAMOUFOX_MODULE",
            ):
                if os.environ.get(key):
                    wolt_env[key] = os.environ[key]
            desired["wolt"] = {
                "command": sys.executable,
                "args": ["-m", "wolt_order_mcp"],
                "env": wolt_env,
            }
        elif (workspace / "bot" / "wolt_mcp.py").exists():
            desired["wolt"] = {
                "command": sys.executable,
                "args": ["-m", "bot.wolt_mcp"],
            }
        ordernet_creds = Path("/srv/secure/bot/ordernet/credentials.json")
        ordernet_mod = workspace / "bot" / "ordernet_mcp.py"
        if ordernet_creds.exists() and ordernet_mod.exists():
            desired["ordernet"] = {
                "command": sys.executable,
                "args": ["-m", "bot.ordernet_mcp"],
            }

    write_lazy_mcp_config(
        mcp_path=mcp_path,
        catalog_path=mcp_path.parent / "mcp-catalog.json",
        desired=desired,
        work_only=work_only,
    )


def _catalog_entry(name: str, spec: dict) -> dict:
    entry = dict(spec)
    blurb = MCP_BLURBS.get(name, "")
    if blurb:
        entry["blurb"] = blurb
    return entry


def write_lazy_mcp_config(
    *,
    mcp_path: Path,
    catalog_path: Path,
    desired: dict[str, dict],
    work_only: bool,
) -> None:
    """Point cursor-agent at self + gateway only.

    Every other server goes into ``mcp-catalog.json``. The gateway starts one
    of them when the model calls ``mcp_load`` or ``mcp_call``. Secrets stay in
    the catalog file (mode 600), not in the file cursor-agent reads.
    """
    config: dict = {}
    existing_servers: dict = {}
    if mcp_path.exists():
        config = json.loads(mcp_path.read_text() or "{}")
        existing_servers = dict(config.get("mcpServers") or {})

    previous: dict = {}
    if catalog_path.exists():
        try:
            loaded = json.loads(catalog_path.read_text() or "{}")
        except json.JSONDecodeError as e:
            log.error("mcp catalog is invalid JSON: %s - refusing to overwrite", e)
            raise
        previous = dict(loaded.get("servers") or {})

    combined = {**previous, **existing_servers}
    extras = {k: v for k, v in combined.items() if k not in MANAGED_MCP_NAMES}
    lazy = {
        name: _catalog_entry(name, spec)
        for name, spec in {**extras, **desired}.items()
        if name != SELF_MCP_NAME
    }
    if work_only:
        dropped = [name for name in lazy if name not in _WORK_ONLY_ALLOWED]
        for name in dropped:
            log.warning("WORK_ONLY_MODE: pruned MCP %r from the lazy catalog", name)
        lazy = {k: v for k, v in lazy.items() if k in _WORK_ONLY_ALLOWED}

    catalog = {"lazy": True, "servers": lazy}
    agent_servers = {
        SELF_MCP_NAME: desired[SELF_MCP_NAME],
        GATEWAY_MCP_NAME: {
            "command": sys.executable,
            "args": ["-m", "bot.mcp_gateway"],
            "env": {"MCP_CATALOG_PATH": str(catalog_path)},
        },
    }
    config["mcpServers"] = agent_servers

    catalog_text = json.dumps(catalog, indent=2) + "\n"
    agent_text = json.dumps(config, indent=2) + "\n"
    catalog_same = catalog_path.exists() and catalog_path.read_text() == catalog_text
    agent_same = mcp_path.exists() and mcp_path.read_text() == agent_text
    if catalog_same and agent_same:
        log.info("lazy MCPs already up to date in %s", mcp_path)
        return

    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    catalog_path.write_text(catalog_text)
    os.chmod(catalog_path, 0o600)
    mcp_path.write_text(agent_text)
    try:
        os.chmod(mcp_path, 0o600)
    except OSError:
        log.warning("could not chmod %s", mcp_path)
    log.info(
        "lazy MCPs: agent sees %s; catalog has %s",
        ", ".join(sorted(agent_servers)),
        ", ".join(sorted(lazy)),
    )


def lazy_server_line(workspace: Path) -> str:
    """One sentence naming the unloaded servers. No tool schemas, no secrets."""
    path = workspace / ".cursor" / "mcp-catalog.json"
    if not path.exists():
        return ""
    try:
        data = json.loads(path.read_text() or "{}")
    except json.JSONDecodeError:
        log.warning("mcp catalog is not valid JSON: %s", path)
        return ""
    if not data.get("lazy"):
        return ""
    servers = data.get("servers") or {}
    if not isinstance(servers, dict) or not servers:
        return ""
    bits: list[str] = []
    for name in sorted(servers):
        spec = servers[name] if isinstance(servers[name], dict) else {}
        blurb = str(spec.get("blurb") or "").strip()
        bits.append(f"{name} ({blurb})" if blurb else str(name))
    return (
        "Not loaded yet. mcp_load one of these, or mcp_call if you already "
        "know the tool: " + ", ".join(bits) + "."
    )


# Legacy shim - keep a single-MCP function name so anything still importing it
# doesn't break.
def ensure_self_mcp(workspace: Path) -> None:
    ensure_mcps(workspace)
