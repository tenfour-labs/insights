"""Live Teamup Launch, Supervision SSE, Trace Anchor, Pass-Through, and Terminal API controller.

Provides the Phase 2 HTTP and SSE backend routes wired into `v2/inspector/server.py`:
  - GET  /api/teamup/preflight?repo=<path>
  - POST /api/teamup/launch
  - POST /api/teamup/stop
  - POST /api/teamup/anchor
  - GET  /api/teamup/live/status?rootId=...
  - GET  /api/teamup/live/stream?rootId=...&since=0   (SSE)
  - GET  /api/passthrough/status
  - POST /api/passthrough/toggle
  - GET  /api/terminal/adapters
  - GET  /api/terminal/frame
  - GET  /api/terminal/stream                        (SSE)
  - POST /api/terminal/popout

Security rules enforced on every call:
  - Bound strictly to 127.0.0.1 loopback.
  - Every POST mutation requires header `X-TF-Insights-Action: 1`.
  - Repo paths are canonicalized and confined to configured allowed roots; traversal and
    shell metacharacters are rejected.
  - Subprocesses always use argv lists (never `shell=True`).
  - Read-only archived boards under `lake/raw/` or `0444` files are never migrated or mutated.
"""

from __future__ import annotations

import dataclasses
import hmac
import importlib.util
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
import uuid
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
REPO_ROOT = V2_ROOT.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

import liveSessionsApi  # noqa: E402
from capture import contextModeBridge  # noqa: E402
from readers import teamupDecoder  # noqa: E402

HOME = Path.home()
DEFAULT_TEAMUP_TOOL_DIR = Path(
    os.environ.get("TF_TEAMUP_TOOL_DIR") or (HOME / "projects" / "active" / "agentOS" / "tools" / "teamup")
)
DEFAULT_TEAMUP_PY = DEFAULT_TEAMUP_TOOL_DIR / "teamup.py"
DEFAULT_BOARD_PY = DEFAULT_TEAMUP_TOOL_DIR / "board.py"
DEFAULT_ACTIVE_PROJECTS_DIR = Path(
    os.environ.get("TF_ACTIVE_PROJECTS_DIR") or (HOME / "projects" / "active")
)
_ENV_REPO_ROOTS = os.environ.get("TF_ALLOWED_REPO_ROOTS", "").strip()
DEFAULT_ALLOWED_REPO_ROOTS = (
    tuple(Path(p).expanduser() for p in _ENV_REPO_ROOTS.split(os.pathsep) if p.strip())
    if _ENV_REPO_ROOTS
    else (HOME / "projects",)
)
DEFAULT_PASSTHROUGH_JOURNAL_DIR = Path(
    os.environ.get("TF_PASSTHROUGH_DIR") or (HOME / "data" / "aiCorpus" / "live" / "passthrough")
)
DEFAULT_CODEX_CONFIG_PATH = HOME / ".codex" / "config.toml"
DEFAULT_HERMES_CONFIG_PATH = HOME / ".hermes" / "config.yaml"
RESCUE_LAKE_MARKER = str((HOME / "data" / "aiCorpus" / "lake" / "raw").resolve())

ACTION_HEADER_NAME = "X-TF-Insights-Action"
ACTION_HEADER_VALUE = "1"
ACTION_TOKEN_HEADER_NAME = "X-TF-Insights-Token"
PREFLIGHT_CACHE_TTL_SECONDS = 30.0
MAX_OBJECTIVE_CHARS = 50_000
MAX_EXCERPT_CHARS = 260_000
ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_SHELL_META_RE = re.compile(r"[\x00-\x1f\x7f;|&$`<>\\]")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,95}$")
_SAFE_WORKTREE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_ROLE_RE = re.compile(r"^[A-Za-z0-9 ._:/-]{1,64}$")
_SAFE_ROOT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

TEAMUP_PROVIDERS = ("claude", "codex", "agy")
PROVIDER_SPECS: dict[str, dict[str, Any]] = {
    "claude": {
        "label": "Claude Code",
        "defaultModel": "claude-fable-5-2",
        "models": ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-2"],
        "efforts": ["max", "xhigh", "high", "medium", "low"],
        "defaultEffort": "max",
        "supportedInTeamup": True,
        "supportsFastMode": False,
    },
    "codex": {
        "label": "Codex",
        "defaultModel": "gpt-6.3-astra",
        "models": ["gpt-6.3-astra", "gpt-6.2-astra"],
        "efforts": ["persistent", "ultra", "max", "xhigh", "high", "medium", "low"],
        "modelEfforts": {
            "gpt-6.3-astra": ["persistent", "ultra", "max", "xhigh", "high", "medium", "low"],
            "gpt-6.2-astra": ["ultra", "max", "xhigh", "high", "medium", "low"],
        },
        "defaultEffort": "max",
        "supportedInTeamup": True,
        "supportsFastMode": True,
    },
    "agy": {
        "label": "Antigravity (Gemini)",
        "defaultModel": "gemini-4-neon-xhigh",
        "models": ["gemini-4-neon-xhigh", "gemini-4-neon-high", "gemini-4-hydrogen-tiered-high"],
        "efforts": ["max", "xhigh", "high", "medium", "low"],
        "defaultEffort": "xhigh",
        "supportedInTeamup": True,
        "supportsFastMode": False,
    },
    "hermes": {
        "label": "Hermes",
        "defaultModel": "claude-fable-5-2",
        "models": ["claude-fable-5-2", "claude-opus-5-5", "gpt-6.2-astra", "gemini-4-neon", "grok-4.7"],
        "efforts": ["ultra", "max", "xhigh", "high", "medium", "low"],
        "defaultEffort": "high",
        "supportedInTeamup": False,
        "supportsFastMode": False,
    },
}


def read_codex_config_settings(config_path: Path = DEFAULT_CODEX_CONFIG_PATH) -> dict[str, Any]:
    """Read top-level `model`, `model_reasoning_effort`, and `service_tier` from ~/.codex/config.toml."""
    out: dict[str, Any] = {"model": None, "effort": None, "fastMode": False}
    if not config_path.is_file():
        return out
    try:
        raw = config_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    parsed: dict[str, Any] = {}
    try:
        doc = tomllib.loads(raw)
        if isinstance(doc, dict):
            parsed = doc
    except Exception:
        parsed = {}

    if parsed:
        val = parsed.get("model")
        if isinstance(val, str) and val.strip() and _SAFE_TOKEN_RE.fullmatch(val.strip()):
            out["model"] = val.strip()
        ef = parsed.get("model_reasoning_effort")
        if isinstance(ef, str) and ef.strip() and _SAFE_TOKEN_RE.fullmatch(ef.strip()):
            out["effort"] = ef.strip().lower()
        tier = parsed.get("service_tier")
        if isinstance(tier, str) and tier.strip().lower() in ("priority", "fast"):
            out["fastMode"] = True
        return out

    # Fallback scan of top-level keys only (stop at first [section] header)
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            break
        m = re.match(r'^model\s*=\s*"([^"]+)"', stripped)
        if m and _SAFE_TOKEN_RE.fullmatch(m.group(1).strip()):
            out["model"] = m.group(1).strip()
        em = re.match(r'^model_reasoning_effort\s*=\s*"([^"]+)"', stripped)
        if em and _SAFE_TOKEN_RE.fullmatch(em.group(1).strip()):
            out["effort"] = em.group(1).strip().lower()
        tm = re.match(r'^service_tier\s*=\s*"([^"]+)"', stripped)
        if tm and tm.group(1).strip().lower() in ("priority", "fast"):
            out["fastMode"] = True
    return out


def read_codex_config_model(config_path: Path = DEFAULT_CODEX_CONFIG_PATH) -> str | None:
    """Read top-level `model` from ~/.codex/config.toml when present and valid."""
    val = read_codex_config_settings(config_path).get("model")
    return str(val) if isinstance(val, str) and val else None


def read_hermes_config_catalog(config_path: Path = DEFAULT_HERMES_CONFIG_PATH) -> dict[str, Any]:
    """Read default model, alias models, and reasoning_effort from ~/.hermes/config.yaml without extra deps."""
    out: dict[str, Any] = {"defaultModel": None, "models": [], "effort": None}
    if not config_path.is_file():
        return out
    try:
        lines = config_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    section = ""
    models: list[str] = []
    for raw_line in lines:
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()
        if indent == 0 and stripped.endswith(":"):
            section = stripped[:-1].strip()
            continue
        if section == "model" and indent >= 2:
            m = re.match(r"^default\s*:\s*['\"]?([^'\"#\s]+)['\"]?", stripped)
            if m and _SAFE_TOKEN_RE.fullmatch(m.group(1)):
                out["defaultModel"] = m.group(1)
        elif section == "agent" and indent >= 2:
            m = re.match(r"^reasoning_effort\s*:\s*['\"]?([^'\"#\s]+)['\"]?", stripped)
            if m and _SAFE_TOKEN_RE.fullmatch(m.group(1)):
                out["effort"] = m.group(1).lower()
        elif section == "model_aliases" and indent >= 4:
            m = re.match(r"^model\s*:\s*['\"]?([^'\"#\s]+)['\"]?", stripped)
            if m and _SAFE_TOKEN_RE.fullmatch(m.group(1)) and m.group(1) not in models:
                models.append(m.group(1))
    out["models"] = models
    return out


def resolve_provider_model_catalog(
    provider_id: str,
    *,
    codex_config_path: Path = DEFAULT_CODEX_CONFIG_PATH,
    hermes_config_path: Path = DEFAULT_HERMES_CONFIG_PATH,
) -> tuple[str, list[str], list[str], str]:
    """Return (defaultModel, models, efforts, defaultEffort) honoring live Codex/Hermes configs."""
    spec = PROVIDER_SPECS[provider_id]
    default_model = str(spec["defaultModel"])
    models = list(spec["models"])
    efforts = list(spec["efforts"])
    default_effort = str(spec.get("defaultEffort") or (efforts[0] if efforts else "max"))

    if provider_id == "codex":
        cfg = read_codex_config_settings(codex_config_path)
        live_model = cfg.get("model")
        if live_model:
            default_model = live_model
            if live_model not in models:
                models = [live_model] + models
            elif models[0] != live_model:
                models = [live_model] + [m for m in models if m != live_model]
        live_effort = cfg.get("effort")
        if isinstance(live_effort, str) and live_effort in efforts:
            default_effort = live_effort
    elif provider_id == "hermes":
        hcfg = read_hermes_config_catalog(hermes_config_path)
        live_default = hcfg.get("defaultModel")
        if isinstance(live_default, str) and live_default:
            default_model = live_default
        merged: list[str] = []
        for m in [default_model, *list(hcfg.get("models") or []), *models]:
            if m and m not in merged:
                merged.append(m)
        models = merged
        live_ef = hcfg.get("effort")
        if isinstance(live_ef, str) and live_ef in efforts:
            default_effort = live_ef

    return default_model, models, efforts, default_effort


class ApiValidationError(ValueError):
    """Client input or security validation failure carrying an HTTP status code."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_param(qs: dict[str, list[str]], key: str, default: str = "") -> str:
    arr = qs.get(key)
    if not arr:
        return default
    return arr[0].strip()


def _bool_param(qs: dict[str, list[str]], key: str, default: bool = False) -> bool:
    raw = _first_param(qs, key, "").lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _int_param(qs: dict[str, list[str]], key: str, default: int, lo: int, hi: int) -> int:
    raw = _first_param(qs, key, "")
    if not raw:
        return default
    try:
        return max(lo, min(hi, int(raw)))
    except ValueError:
        return default


def _extract_host_without_port(raw_host: str) -> str:
    text = (raw_host or "").strip().lower()
    if not text:
        return ""
    if text.startswith("["):
        end = text.find("]")
        return text[1:end] if end != -1 else text
    if ":" in text:
        return text.rsplit(":", 1)[0]
    return text


def _extract_host_and_port(raw_host: str) -> tuple[str, int | None]:
    text = (raw_host or "").strip().lower()
    if not text:
        return "", None
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            return text, None
        host = text[1:end]
        rest = text[end + 1 :]
        if rest.startswith(":"):
            try:
                return host, int(rest[1:])
            except ValueError:
                return host, -1
        return host, None
    if ":" in text:
        h, p = text.rsplit(":", 1)
        try:
            return h, int(p)
        except ValueError:
            return h, -1
    return text, None


def validate_loopback_request(headers: Any) -> tuple[bool, str | None]:
    """Reject DNS-rebinding Host headers, cross-site/cross-port Origin headers, and Sec-Fetch-Site: cross-site."""
    if headers is None:
        return True, None
    raw_host = str(headers.get("Host") or "").strip()
    host_only = ""
    host_port: int | None = None
    if raw_host:
        host_only, host_port = _extract_host_and_port(raw_host)
        if host_only not in ALLOWED_LOOPBACK_HOSTS or host_port == -1:
            return False, f"Rejected non-loopback Host header: {raw_host}"
    raw_sfs = str(headers.get("Sec-Fetch-Site") or "").strip().lower()
    if raw_sfs == "cross-site":
        return False, "Rejected cross-site Sec-Fetch-Site header"
    raw_origin = str(headers.get("Origin") or "").strip()
    if raw_origin:
        try:
            parsed = urllib.parse.urlsplit(raw_origin)
            origin_host = (parsed.hostname or "").lower()
            origin_port = parsed.port
        except ValueError:
            return False, f"Rejected malformed Origin header: {raw_origin}"
        if parsed.scheme not in ("http", "https") or origin_host not in ALLOWED_LOOPBACK_HOSTS:
            return False, f"Rejected non-loopback Origin header: {raw_origin}"
        if raw_host and host_port is not None:
            effective_origin_port = origin_port if origin_port is not None else (443 if parsed.scheme == "https" else 80)
            if effective_origin_port != host_port:
                return False, f"Rejected cross-port Origin header: {raw_origin} (expected port {host_port})"
    return True, None


def require_action_header(headers: Any, expected_token: str | None = None) -> tuple[bool, str | None]:
    """Verify loopback Host/Origin, action header, and per-launch cryptographic token on mutations."""
    ok_loop, loop_err = validate_loopback_request(headers)
    if not ok_loop:
        return False, loop_err
    val = ""
    if headers is not None:
        val = str(headers.get(ACTION_HEADER_NAME) or "").strip()
    if val != ACTION_HEADER_VALUE:
        return False, f"Missing required {ACTION_HEADER_NAME}: {ACTION_HEADER_VALUE} header"
    if expected_token:
        provided = str(headers.get(ACTION_TOKEN_HEADER_NAME) or "").strip() if headers is not None else ""
        if not provided or not hmac.compare_digest(provided, expected_token):
            return False, f"Missing or invalid {ACTION_TOKEN_HEADER_NAME} header"
    return True, None


def _load_board_module(board_py_path: Path = DEFAULT_BOARD_PY) -> Any:
    """Dynamically load agentOS/tools/teamup/board.py without polluting sys.modules."""
    mod_name = "_tf_insights_teamup_board"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    if not board_py_path.is_file():
        raise RuntimeError(f"board.py not found at {board_py_path}")
    spec = importlib.util.spec_from_file_location(mod_name, str(board_py_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load board.py from {board_py_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _import_passthrough_logger() -> Any | None:
    try:
        from capture.passthroughLogger import LocalPassthroughLogger
        return LocalPassthroughLogger
    except Exception:
        return None


def _import_live_tailer() -> Any | None:
    try:
        from capture.liveTailer import LiveRunTailer
        return LiveRunTailer
    except Exception:
        return None


def _import_terminal_api() -> Any | None:
    try:
        from terminal import terminalApi
        return terminalApi
    except Exception:
        return None


def _import_intervene_controller() -> Any | None:
    try:
        from control.interveneController import InterveneController
        return InterveneController
    except Exception:
        return None


def _format_sse(event_name: str, payload: dict[str, Any], event_id: int | None = None) -> str:
    head = f"id: {event_id}\n" if event_id is not None else ""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    return f"{head}event: {event_name}\ndata: {body}\n\n"


def _validate_safe_text(val: Any, label: str, *, pattern: re.Pattern[str], allow_empty: bool = False) -> str:
    text = str(val or "").strip()
    if not text:
        if allow_empty:
            return ""
        raise ApiValidationError(f"Field '{label}' is required.", 400)
    if _SHELL_META_RE.search(text) or not pattern.fullmatch(text):
        raise ApiValidationError(f"Field '{label}' contains unsupported or unsafe characters.", 400)
    return text


def _normalize_access_mode(raw: Any) -> str:
    mode = str(raw or "read_only").strip().lower().replace("-", "_")
    if mode in ("read_only", "readonly", "ro"):
        return "read_only"
    if mode in ("worktree", "wt"):
        return "worktree"
    if mode in ("write",):
        return "write"
    raise ApiValidationError(
        f"Invalid accessMode '{raw}'; expected 'read_only', 'worktree', or 'write'.", 400
    )


def _is_read_only_archived_board(board_path: Path, source: str | None = None) -> bool:
    """Return True if a board lives in a rescued read-only archive or is chmod read-only."""
    if source and source.lower() in ("rescue", "phase0_rescue"):
        return True
    try:
        resolved = str(board_path.resolve())
    except OSError:
        resolved = str(board_path)
    if resolved.startswith(RESCUE_LAKE_MARKER) or "/lake/raw/" in resolved:
        return True
    if board_path.exists():
        try:
            mode = board_path.stat().st_mode & 0o777
            if (mode & 0o222) == 0:
                return True
        except OSError:
            return True
    return False


def _sanitized_child_env() -> dict[str, str]:
    """Return os.environ without parent-session ANTIGRAVITY_* nesting vars.

    When server.py is restarted from an Antigravity agent shell, inherited
    ANTIGRAVITY_* variables cause child `agy models` auth probes and `teamup ask
    agy` launches to time out waiting on the parent agent's Language Server.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("ANTIGRAVITY_")}


def _git_out(repo_path: Path, args: list[str], timeout: float = 3.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def _board_provider_for(provider: str) -> str:
    """Map provider names to board.sqlite agents.provider CHECK values ('claude','openai','google','human')."""
    p = (provider or "").strip().lower()
    if p == "claude":
        return "claude"
    if p in ("codex", "openai"):
        return "openai"
    if p in ("agy", "gemini", "google"):
        return "google"
    return "human"


OWNER_SEG_START = "<!-- tf-segment:owner_request:start -->"
OWNER_SEG_END = "<!-- tf-segment:owner_request:end -->"


def _render_participant_brief(
    *,
    run_id: str,
    objective: str,
    participant: _ManagedParticipant,
    all_participants: list[_ManagedParticipant],
    orchestrator: str,
    is_lead: bool,
) -> str:
    """Render a dedicated per-participant brief preserving Darrell's verbatim request and collaboration contract."""
    is_multilateral = len(all_participants) > 1
    scope_desc = (
        f"worktree `{participant.worktree_name}` (isolated write checkout)"
        if participant.access_mode == "worktree"
        else ("write in main checkout" if participant.access_mode == "write" else "read-only (do not edit files)")
    )
    if participant.writable_scope:
        scope_desc += f"; assigned scope: `{participant.writable_scope}`"

    lines: list[str] = [
        f"# Assignment for `{participant.participant_id}`",
        "",
        f"- Run ID: `{run_id}`",
        f"- Participant ID: `{participant.participant_id}`",
        f"- Provider: `{participant.provider}`",
        f"- Role: `{participant.role}`" + (" (Lead / Orchestrator)" if is_lead and is_multilateral else ""),
        f"- Checkout access: {scope_desc}",
        "",
    ]

    if participant.assignment_brief:
        lines += [
            "## Participant Mandate",
            "",
            participant.assignment_brief.strip(),
            "",
        ]

    lines += [
        "## Owner Request (Verbatim)",
        "",
        OWNER_SEG_START,
        objective.strip(),
        OWNER_SEG_END,
        "",
    ]

    if is_multilateral:
        lines += [
            "## Peer Roster",
            "",
        ]
        for peer in all_participants:
            peer_scope = (
                f"worktree `{peer.worktree_name}`"
                if peer.access_mode == "worktree"
                else ("write" if peer.access_mode == "write" else "read-only")
            )
            if peer.writable_scope:
                peer_scope += f" ({peer.writable_scope})"
            tag = " (you)" if peer.participant_id == participant.participant_id else ""
            lines.append(
                f"- `{peer.participant_id}`{tag}: provider `{peer.provider}`, role `{peer.role}`, "
                f"model `{peer.requested_model}`, access {peer_scope}"
            )

        lines += [
            "",
            "## Multilateral Collaboration Contract",
            "",
            f"Shared board thread: `{run_id}` (use `teamup board` in this repository).",
            f"1. **Independent investigation first:** Form your own analysis and check primary repo evidence before adopting another participant's view.",
            f"2. **Direct peer exchange and objection:** Read peer notes with `teamup board read --thread {run_id}` and address peers directly with `teamup board post --as {participant.participant_id} --to <peer_id|all> --thread {run_id} --kind <claim|question|veto|result|note> --body \"...\"`.",
            f"3. **Recorded position revisions:** If peer evidence changes your conclusion, post `teamup board post --as {participant.participant_id} --to all --thread {run_id} --kind revision --reply-to <message_id> --body \"...\"` naming what changed and why.",
            f"4. **Checkout discipline:** Respect your assigned checkout access ({scope_desc}) and never edit files outside your writable scope.",
        ]
        if is_lead:
            lines.append(
                f"5. **Lead synthesis:** As lead (`{orchestrator}`), collect peer contributions from board thread `{run_id}` and peer outputs, synthesize the recommendation with supporting evidence, and explicitly preserve any consequential unresolved disagreements."
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


@dataclasses.dataclass
class _RootStreamState:
    """Thread-safe monotonic event log and notification hub for one Teamup rootId."""

    root_id: str
    root_path: Path | None = None
    tailer: Any = None
    tailer_cursor: int = 0
    cursor_seq: int = 0
    events: list[tuple[int, str, dict[str, Any]]] = dataclasses.field(default_factory=list)
    seen_event_ids: set[str] = dataclasses.field(default_factory=set)
    cond: threading.Condition = dataclasses.field(default_factory=threading.Condition)

    def publish(self, event_name: str, payload: dict[str, Any], dedupe_id: str | None = None) -> int | None:
        with self.cond:
            if dedupe_id and dedupe_id in self.seen_event_ids:
                return None
            if dedupe_id:
                self.seen_event_ids.add(dedupe_id)
            self.cursor_seq += 1
            seq = self.cursor_seq
            out_payload = dict(payload)
            out_payload["cursorSeq"] = seq
            out_payload.setdefault("type", event_name)
            out_payload.setdefault("rootId", self.root_id)
            out_payload.setdefault("tsUtc", _utc_now_iso())
            self.events.append((seq, event_name, out_payload))
            # Keep bounded ring of last 10,000 live events in memory
            if len(self.events) > 10_000:
                self.events = self.events[-10_000:]
            self.cond.notify_all()
            return seq

    def sync_from_tailer(self) -> int:
        if self.tailer is None:
            return 0
        try:
            new_events = self.tailer.events_since(self.tailer_cursor, poll_first=True)
        except Exception:
            return 0
        added = 0
        for ev in new_events:
            t_cur = int(ev.get("cursor_seq") or 0)
            if t_cur > self.tailer_cursor:
                self.tailer_cursor = t_cur
            dedupe_id = str(ev.get("event_id") or "") or None
            raw_type = str(ev.get("event_type") or "trace_event")
            if raw_type == "board_message":
                sse_name = "board_message"
                payload = {
                    "type": "board_message",
                    "eventId": dedupe_id,
                    "message": ev.get("payload") or {},
                    "text": ev.get("text") or "",
                    "tsUtc": ev.get("ts_utc") or ev.get("observed_at_utc") or _utc_now_iso(),
                }
            elif raw_type == "anchor_pinned":
                sse_name = "anchor_pinned"
                payload = {
                    "type": "anchor_pinned",
                    "eventId": dedupe_id,
                    "anchor": ev.get("payload") or {},
                    "text": ev.get("text") or "",
                    "tsUtc": ev.get("ts_utc") or ev.get("observed_at_utc") or _utc_now_iso(),
                }
            elif raw_type == "participant_status":
                sse_name = "participant_status"
                part_row = ev.get("payload") or {}
                payload = {
                    "type": "participant_status",
                    "eventId": dedupe_id,
                    "participant": part_row,
                    "status": part_row.get("status") or "",
                    "tsUtc": ev.get("ts_utc") or ev.get("observed_at_utc") or _utc_now_iso(),
                }
            else:
                sse_name = "trace_event"
                payload = {
                    "type": "trace_event",
                    "eventId": dedupe_id,
                    "source": ev.get("source") or "run_events",
                    "launchName": ev.get("launch_name"),
                    "provider": ev.get("provider"),
                    "kind": ev.get("kind") or "meta",
                    "lineNo": ev.get("line_no"),
                    "byteOffset": ev.get("byte_offset"),
                    "text": ev.get("text") or "",
                    "event": ev,
                    "tsUtc": ev.get("ts_utc") or ev.get("observed_at_utc") or _utc_now_iso(),
                }
            if self.publish(sse_name, payload, dedupe_id=dedupe_id) is not None:
                added += 1
        return added

    def snapshot_since(self, since_seq: int) -> list[tuple[int, str, dict[str, Any]]]:
        with self.cond:
            return [item for item in self.events if item[0] > since_seq]


@dataclasses.dataclass
class _ManagedParticipant:
    participant_id: str
    run_id: str
    provider: str
    role: str
    requested_model: str
    observed_model: str | None
    effort: str
    access_mode: str
    worktree_name: str
    brief_path: str | None = None
    assignment_brief: str = ""
    writable_scope: str = ""
    status: str = "pending"
    launch_id: str | None = None
    launch_name: str | None = None
    provider_session_id: str | None = None
    pid: int | None = None
    exit_code: int | None = None
    proc: subprocess.Popen[str] | None = None
    updated_at: str = dataclasses.field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "participantId": self.participant_id,
            "runId": self.run_id,
            "provider": self.provider,
            "role": self.role,
            "requestedModel": self.requested_model,
            "observedModel": self.observed_model,
            "effort": self.effort,
            "accessMode": self.access_mode,
            "worktreeName": self.worktree_name,
            "briefPath": self.brief_path,
            "assignmentBrief": self.assignment_brief,
            "writableScope": self.writable_scope,
            "status": self.status,
            "launchId": self.launch_id,
            "launchName": self.launch_name,
            "providerSessionId": self.provider_session_id,
            "pid": self.pid,
            "exitCode": self.exit_code,
            "updatedAtUtc": self.updated_at,
        }


@dataclasses.dataclass
class _ManagedRun:
    run_id: str
    root_id: str
    repo_path: Path
    teamup_dir: Path
    board_path: Path
    brief_path: Path
    objective: str
    orchestrator: str
    open_mode: bool
    dry_run: bool
    status: str
    passthrough_port: int | None
    created_at: str
    updated_at: str
    participants: list[_ManagedParticipant] = dataclasses.field(default_factory=list)
    journal_dir: Path | None = None


class LiveTeamupController:
    """Thread-safe controller for Live Teamup preflight, launches, trace anchors, SSE, and terminal proxy."""

    def __init__(
        self,
        *,
        teamup_service: Any = None,
        allowed_repo_roots: list[Path] | tuple[Path, ...] | None = None,
        active_projects_dir: Path = DEFAULT_ACTIVE_PROJECTS_DIR,
        teamup_py_path: Path = DEFAULT_TEAMUP_PY,
        board_py_path: Path = DEFAULT_BOARD_PY,
        codex_config_path: Path = DEFAULT_CODEX_CONFIG_PATH,
        passthrough_journal_dir: Path = DEFAULT_PASSTHROUGH_JOURNAL_DIR,
        passthrough_factory: Callable[..., Any] | None = None,
        tailer_factory: Callable[..., Any] | None = None,
        terminal_api_module: Any = None,
        provider_checker: Callable[[str], dict[str, Any]] | None = None,
        process_spawner: Callable[..., subprocess.Popen[str]] | None = None,
        sse_poll_interval_s: float = 0.25,
        sse_heartbeat_interval_s: float = 5.0,
        stop_grace_timeout_s: float = 12.0,
    ) -> None:
        self.teamup_service = teamup_service
        roots = allowed_repo_roots if allowed_repo_roots is not None else DEFAULT_ALLOWED_REPO_ROOTS
        self.allowed_repo_roots = [Path(p).expanduser().resolve() for p in roots]
        self.active_projects_dir = Path(active_projects_dir).expanduser()
        self.teamup_py_path = Path(teamup_py_path).expanduser()
        self.board_py_path = Path(board_py_path).expanduser()
        self.codex_config_path = Path(codex_config_path).expanduser()
        self.passthrough_journal_dir = Path(passthrough_journal_dir).expanduser()
        self._passthrough_factory = passthrough_factory
        self._tailer_factory = tailer_factory
        self._terminal_api_override = terminal_api_module
        self._provider_checker = provider_checker
        self._process_spawner = process_spawner
        self.sse_poll_interval_s = max(0.05, float(sse_poll_interval_s))
        self.sse_heartbeat_interval_s = max(0.1, float(sse_heartbeat_interval_s))
        self.stop_grace_timeout_s = max(0.5, float(stop_grace_timeout_s))

        self._lock = threading.RLock()
        self._shutdown_event = threading.Event()
        self._preflight_cache_ts: float = 0.0
        self._preflight_providers_cache: list[dict[str, Any]] | None = None
        self._passthrough: Any = None
        self._runs_by_id: dict[str, _ManagedRun] = {}
        self._runs_by_root: dict[str, _ManagedRun] = {}
        self._runs_by_root_list: dict[str, list[_ManagedRun]] = {}
        self._streams_by_root: dict[str, _RootStreamState] = {}
        self._root_paths: dict[str, Path] = {}
        self._watchers: list[threading.Thread] = []
        self._codex_clients: dict[str, Any] = {}
        self._intervene_controller: Any = None

    def _intervene(self) -> Any:
        if self._intervene_controller is None:
            cls = _import_intervene_controller()
            if cls is None:
                raise ApiValidationError("InterveneController module is not installed.", 503)

            def _check_frame(adapter: str, pane_id: str, expected_gen: str | None) -> dict[str, Any]:
                tapi = self._terminal_api()
                if tapi is None:
                    return {"ok": True, "stale": False}
                return tapi.handle_get_frame(adapter, pane_id, camera_safe=False, expected_generation=expected_gen)

            self._intervene_controller = cls(
                board_loader=self._board,
                codex_client_resolver=lambda key: self._codex_clients.get(key),
                terminal_frame_checker=_check_frame,
            )
        return self._intervene_controller

    def _board(self) -> Any:
        return _load_board_module(self.board_py_path)

    def _teamup_launcher_available(self) -> bool:
        return bool(self.teamup_py_path.is_file() and self.board_py_path.is_file())

    def _terminal_api(self) -> Any | None:
        if self._terminal_api_override is not None:
            return self._terminal_api_override
        return _import_terminal_api()

    def _invalidate_teamup_cache(self, teamup_dir: Path | None = None) -> None:
        svc = self.teamup_service
        if svc is None:
            return
        if teamup_dir is not None:
            try:
                resolved = teamup_dir.resolve()
                under_active = (
                    self.active_projects_dir.is_dir()
                    and resolved.is_relative_to(self.active_projects_dir.resolve())
                )
            except (OSError, ValueError):
                under_active = False
                resolved = teamup_dir
            if not under_active:
                extra = list(svc.extra_roots or [])
                if all(Path(p).resolve() != resolved for p in extra):
                    extra.append(resolved)
                    svc.extra_roots = extra
        with svc._lock:
            svc._cache_ts = 0.0

    # ------------------------------------------------------------------ path & security validation

    def validate_repo_path(self, raw_path: str) -> Path:
        """Validate a repository path strictly within allowed_repo_roots with zero traversal."""
        text = str(raw_path or "").strip()
        if not text:
            raise ApiValidationError("repoPath is required.", 400)
        if _SHELL_META_RE.search(text):
            raise ApiValidationError("repoPath contains forbidden characters.", 400)
        # Reject explicit parent traversal segments before resolution
        raw_parts = Path(text).parts
        if ".." in raw_parts:
            raise ApiValidationError("Path traversal ('..') is rejected.", 403)
        expanded = Path(text).expanduser()
        try:
            resolved = expanded.resolve(strict=True)
        except OSError as exc:
            raise ApiValidationError(f"Repository path does not exist: {text}", 400) from exc
        if not resolved.is_dir():
            raise ApiValidationError(f"Repository path is not a directory: {text}", 400)
        allowed = any(resolved == root or resolved.is_relative_to(root) for root in self.allowed_repo_roots)
        if not allowed:
            raise ApiValidationError(
                f"Repository path '{resolved}' is outside allowed repository roots.", 403
            )
        return resolved

    def _canonical_root_id_for_teamup_dir(self, teamup_dir: Path) -> str:
        resolved = teamup_dir.resolve()
        if resolved == teamupDecoder.FIRST_PROOF_ROOT.resolve():
            return "first-proof-20261211"
        if resolved == (HOME / ".teamup").resolve():
            return teamupDecoder.eid("teamup_root", "live", ".teamup")
        try:
            if teamupDecoder.ACTIVE_PROJECTS_DIR.is_dir() and resolved.is_relative_to(
                teamupDecoder.ACTIVE_PROJECTS_DIR.resolve()
            ):
                enc_key = teamupDecoder._canonical_repo_key_from_live_teamup(resolved)
                return teamupDecoder.eid("teamup_root", "live", enc_key)
        except (OSError, ValueError):
            pass
        return teamupDecoder.eid("teamup_root", "custom", str(resolved))

    def _discover_allowed_repos(self) -> list[dict[str, Any]]:
        repos: list[dict[str, Any]] = []
        seen: set[str] = set()
        scan_dirs: list[Path] = []
        if self.active_projects_dir.is_dir():
            scan_dirs.append(self.active_projects_dir)
        for root in self.allowed_repo_roots:
            if root.is_dir() and root not in scan_dirs:
                scan_dirs.append(root)

        for base in scan_dirs:
            try:
                children = sorted(base.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for child in children:
                if not child.is_dir() or child.name.startswith("."):
                    continue
                if not (child / ".git").exists():
                    continue
                try:
                    resolved = child.resolve()
                except OSError:
                    continue
                key = str(resolved)
                if key in seen:
                    continue
                if not any(resolved == ar or resolved.is_relative_to(ar) for ar in self.allowed_repo_roots):
                    continue
                seen.add(key)
                rc, branch_out = _git_out(resolved, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=1.5)
                repos.append(
                    {
                        "path": key,
                        "name": resolved.name,
                        "branch": branch_out.strip() if rc == 0 and branch_out.strip() else "main",
                        "hasTeamup": (resolved / ".teamup").is_dir(),
                    }
                )
        return repos

    # ------------------------------------------------------------------ passthrough management

    def get_passthrough_status(self) -> dict[str, Any]:
        with self._lock:
            pt = self._passthrough
            if pt is not None:
                try:
                    st = dict(pt.status())
                    st.setdefault("ok", True)
                    st["available"] = True
                    return st
                except Exception as exc:
                    return {
                        "ok": False,
                        "available": True,
                        "running": False,
                        "host": "127.0.0.1",
                        "port": None,
                        "baseUrl": None,
                        "anthropicBaseUrl": None,
                        "openaiBaseUrl": None,
                        "requestsCaptured": 0,
                        "sseEventsCaptured": 0,
                        "opaqueBlobsPreserved": 0,
                        "bytesCaptured": 0,
                        "journalPath": None,
                        "error": str(exc),
                    }
            cls = self._passthrough_factory or _import_passthrough_logger()
            return {
                "ok": True,
                "available": cls is not None,
                "running": False,
                "host": "127.0.0.1",
                "port": None,
                "baseUrl": None,
                "anthropicBaseUrl": None,
                "openaiBaseUrl": None,
                "requestsCaptured": 0,
                "sseEventsCaptured": 0,
                "opaqueBlobsPreserved": 0,
                "bytesCaptured": 0,
                "journalPath": None,
            }

    def _start_passthrough_locked(self, journal_dir: Path | None = None) -> dict[str, Any]:
        if self._passthrough is not None:
            st = dict(self._passthrough.status())
            if st.get("running"):
                st.setdefault("ok", True)
                st["available"] = True
                return st
        cls = self._passthrough_factory or _import_passthrough_logger()
        if cls is None:
            return {
                "ok": False,
                "available": False,
                "running": False,
                "host": "127.0.0.1",
                "port": None,
                "baseUrl": None,
                "error": "LocalPassthroughLogger module is not installed.",
            }
        jdir = (journal_dir or self.passthrough_journal_dir).expanduser()
        jdir.mkdir(parents=True, exist_ok=True)
        requested_port = 0
        raw_port = (os.environ.get("TF_PASSTHROUGH_PORT") or "").strip()
        if raw_port.isdigit():
            parsed_port = int(raw_port)
            if 1024 <= parsed_port <= 65535:
                requested_port = parsed_port
        port_fallback = False
        logger = cls(host="127.0.0.1", port=requested_port, journal_dir=jdir)
        try:
            st = dict(logger.start())
        except OSError:
            if requested_port == 0:
                raise
            port_fallback = True
            logger = cls(host="127.0.0.1", port=0, journal_dir=jdir)
            st = dict(logger.start())
        self._passthrough = logger
        st.setdefault("ok", True)
        st["available"] = True
        if requested_port:
            st["requestedPort"] = requested_port
            st["portFallback"] = port_fallback
        return st

    def _stop_passthrough_locked(self) -> dict[str, Any]:
        if self._passthrough is not None:
            pt = self._passthrough
            try:
                pt.stop()
                if hasattr(pt, "seal_journal"):
                    try:
                        pt.seal_journal()
                    except Exception:
                        pass
            finally:
                self._passthrough = None
        return self.get_passthrough_status()

    def post_passthrough_toggle(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload if isinstance(payload, dict) else {}
        with self._lock:
            currently_running = False
            if self._passthrough is not None:
                try:
                    currently_running = bool(self._passthrough.status().get("running"))
                except Exception:
                    currently_running = False
            desired = (
                bool(body["enabled"]) if "enabled" in body and body["enabled"] is not None else (not currently_running)
            )
            if desired:
                return self._start_passthrough_locked()
            return self._stop_passthrough_locked()

    # ------------------------------------------------------------------ context mode (default-enabled)

    def get_context_mode_status(self) -> dict[str, Any]:
        return contextModeBridge.get_status()

    def post_context_mode_toggle(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload if isinstance(payload, dict) else {}
        with self._lock:
            current = contextModeBridge.load_enabled_state()
            desired = (
                bool(body["enabled"]) if "enabled" in body and body["enabled"] is not None else (not current)
            )
            contextModeBridge.save_enabled_state(desired)
        return self.get_context_mode_status()

    # ------------------------------------------------------------------ preflight

    def _check_one_provider(self, provider_id: str) -> dict[str, Any]:
        if self._provider_checker is not None:
            return self._provider_checker(provider_id)

        spec = PROVIDER_SPECS[provider_id]
        default_model, models, efforts, default_effort = resolve_provider_model_catalog(
            provider_id,
            codex_config_path=self.codex_config_path,
        )
        supported_in_teamup = bool(spec.get("supportedInTeamup", False))
        supports_fast_mode = bool(spec.get("supportsFastMode", False))
        default_fast_mode = (
            bool(read_codex_config_settings(self.codex_config_path).get("fastMode"))
            if provider_id == "codex"
            else False
        )
        model_efforts = dict(spec.get("modelEfforts") or {})
        extra_caps: dict[str, Any] = {
            "supportedInTeamup": supported_in_teamup,
            "supportsFastMode": supports_fast_mode,
            "defaultFastMode": default_fast_mode,
            "modelEfforts": model_efforts,
        }
        if not supported_in_teamup:
            binary = shutil.which(provider_id) or (
                str(HOME / ".local" / "bin" / provider_id)
                if (HOME / ".local" / "bin" / provider_id).is_file()
                else None
            )
            installed = bool(binary)
            has_cfg = DEFAULT_HERMES_CONFIG_PATH.is_file() if provider_id == "hermes" else False
            return {
                "id": provider_id,
                "label": spec["label"],
                "available": installed,
                "authStatus": ("authenticated" if has_cfg else "ready") if installed else "unavailable",
                "detail": (
                    "Hermes CLI ready for standard chat via Herdr (multi-model Teamup supports Claude, Codex, and Gemini)."
                    if installed
                    else "Hermes CLI is not installed on PATH."
                ),
                "defaultModel": default_model,
                "defaultEffort": default_effort,
                "models": models,
                "efforts": efforts,
                **extra_caps,
            }

        if not self._teamup_launcher_available():
            cli_name = {"claude": "claude", "codex": "codex", "agy": "agy"}.get(provider_id, provider_id)
            herdr_ready = bool(liveSessionsApi.is_herdr_available())
            cli_found = bool(shutil.which(cli_name))
            if herdr_ready and cli_found:
                return {
                    "id": provider_id,
                    "label": spec["label"],
                    "available": True,
                    "authStatus": "ready",
                    "detail": (
                        f"{spec['label']} CLI ready for single-agent chat via Herdr "
                        "(set TF_TEAMUP_TOOL_DIR for multi-agent Teamups)."
                    ),
                    "defaultModel": default_model,
                    "defaultEffort": default_effort,
                    "models": models,
                    "efforts": efforts,
                    **extra_caps,
                    "supportedInTeamup": False,
                }
            return {
                "id": provider_id,
                "label": spec["label"],
                "available": False,
                "authStatus": "missing_launcher",
                "detail": "Optional teamup CLI not configured (set TF_TEAMUP_TOOL_DIR for multi-agent Teamups).",
                "defaultModel": default_model,
                "defaultEffort": default_effort,
                "models": models,
                "efforts": efforts,
                **extra_caps,
                "supportedInTeamup": False,
            }

        try:
            proc = subprocess.run(
                [sys.executable, str(self.teamup_py_path), "check", provider_id],
                env=_sanitized_child_env(),
                capture_output=True,
                text=True,
                timeout=12.0,
                check=False,
            )
            detail = (proc.stdout or proc.stderr or "").strip().splitlines()
            summary = detail[-1] if detail else ("logged in" if proc.returncode == 0 else "auth check failed")
            ok = proc.returncode == 0
            return {
                "id": provider_id,
                "label": spec["label"],
                "available": ok,
                "authStatus": "authenticated" if ok else "unauthenticated",
                "detail": summary[:200],
                "defaultModel": default_model,
                "defaultEffort": default_effort,
                "models": models,
                "efforts": efforts,
                **extra_caps,
            }
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "id": provider_id,
                "label": spec["label"],
                "available": False,
                "authStatus": "error",
                "detail": f"Check timed out or failed: {exc}",
                "defaultModel": default_model,
                "defaultEffort": default_effort,
                "models": models,
                "efforts": efforts,
                **extra_caps,
            }

    def _get_providers_preflight(self, refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            if (
                not refresh
                and self._preflight_providers_cache is not None
                and (now - self._preflight_cache_ts) < PREFLIGHT_CACHE_TTL_SECONDS
            ):
                return list(self._preflight_providers_cache)

        results: list[dict[str, Any]] = []
        for pid in ("claude", "codex", "agy", "hermes"):
            results.append(self._check_one_provider(pid))

        with self._lock:
            self._preflight_providers_cache = list(results)
            self._preflight_cache_ts = time.monotonic()
        return results

    def _build_capture_tiers(self, pt_status: dict[str, Any]) -> list[dict[str, Any]]:
        pt_running = bool(pt_status.get("running"))
        pt_url = pt_status.get("baseUrl") or "http://127.0.0.1:<ephemeral>"
        return [
            {
                "tier": "Tier 1",
                "name": "Local 127.0.0.1 API pass-through logger",
                "endpoint": str(pt_url),
                "status": "active" if pt_running else ("ready" if pt_status.get("available") else "unavailable"),
                "detail": "Routes ANTHROPIC_BASE_URL and OPENAI_BASE_URL through 127.0.0.1 with TLS verification intact.",
                "flags": ["ANTHROPIC_BASE_URL", "OPENAI_BASE_URL"],
            },
            {
                "tier": "Tier 2",
                "name": "Stream-JSON and detailed reasoning summaries",
                "endpoint": "stdout/events.jsonl",
                "status": "active",
                "detail": "Claude runs with --output-format stream-json --verbose --include-partial-messages; Codex uses model_reasoning_summary=detailed.",
                "flags": ["--include-partial-messages", "showThinkingSummaries", "model_reasoning_summary"],
            },
            {
                "tier": "Tier 3",
                "name": "Incremental byte-offset tailer",
                "endpoint": ".teamup/runs/*/events.jsonl + board.sqlite",
                "status": "active",
                "detail": "Tracks (inode, byte_offset) live with online SQLite backup reads and cleanupPeriodDays >= 99999.",
                "flags": ["cleanupPeriodDays"],
            },
            {
                "tier": "Tier 4",
                "name": "Verbatim raw opaque blob archive",
                "endpoint": "SHA-256 immutable journals",
                "status": "active",
                "detail": "Preserves encrypted_content, signature, and redacted_thinking verbatim with SHA-256 digests.",
                "flags": ["encrypted_content", "signature"],
            },
        ]

    def get_preflight(self, qs: dict[str, list[str]] | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()
        qs = qs or {}
        refresh = _first_param(qs, "refresh") == "1"
        raw_repo = _first_param(qs, "repo")
        allowed_repos = self._discover_allowed_repos()

        repo_path: Path | None = None
        if raw_repo:
            repo_path = self.validate_repo_path(raw_repo)
        elif allowed_repos:
            preferred = next((r for r in allowed_repos if r["name"] == "corpus-warehouse"), allowed_repos[0])
            repo_path = Path(preferred["path"])

        if repo_path is not None:
            rc_br, br_out = _git_out(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
            rc_sha, sha_out = _git_out(repo_path, ["rev-parse", "--short", "HEAD"])
            rc_st, st_out = _git_out(repo_path, ["status", "--porcelain"])
            dirty_lines = [ln for ln in st_out.splitlines() if ln.strip()] if rc_st == 0 else []
            dirty_count = len(dirty_lines)
        else:
            rc_br, br_out = 1, ""
            rc_sha, sha_out = 1, ""
            dirty_count = 0

        providers = self._get_providers_preflight(refresh=refresh)
        pt_status = self.get_passthrough_status()
        cm_status = self.get_context_mode_status()
        tiers = self._build_capture_tiers(pt_status)

        return {
            "ok": True,
            "repoPath": str(repo_path) if repo_path is not None else "",
            "repoName": repo_path.name if repo_path is not None else "",
            "branch": br_out.strip() if rc_br == 0 and br_out.strip() else ("detached" if repo_path is not None else ""),
            "headSha": sha_out.strip() if rc_sha == 0 and sha_out.strip() else ("none" if repo_path is not None else ""),
            "dirtyCount": dirty_count,
            "omittedLocalChangesCount": dirty_count,
            "providers": providers,
            "captureTiers": tiers,
            "passthrough": pt_status,
            "contextMode": cm_status,
            "allowedRepos": allowed_repos,
            "chatLauncher": {
                "herdrAvailable": bool(liveSessionsApi.is_herdr_available()),
                "teamupAvailable": self._teamup_launcher_available(),
                "allowedRepoRoots": [str(p) for p in self.allowed_repo_roots],
            },
            "queryMs": round((time.perf_counter() - t0) * 1000, 1),
        }

    # ------------------------------------------------------------------ live stream registry

    def _get_or_create_stream(
        self,
        root_id: str,
        *,
        root_path: Path | None = None,
        journal_dir: Path | None = None,
    ) -> _RootStreamState:
        with self._lock:
            stream = self._streams_by_root.get(root_id)
            if stream is None:
                stream = _RootStreamState(root_id=root_id, root_path=root_path)
                self._streams_by_root[root_id] = stream
            if root_path is not None:
                stream.root_path = root_path
                self._root_paths[root_id] = root_path
            if stream.tailer is None and stream.root_path is not None and stream.root_path.exists():
                t_cls = self._tailer_factory or _import_live_tailer()
                if t_cls is not None:
                    try:
                        stream.tailer = t_cls(stream.root_path, journal_dir=journal_dir)
                    except Exception:
                        stream.tailer = None
            return stream

    # ------------------------------------------------------------------ launch & stop

    def _build_dry_run_command(
        self,
        run_dir: Path,
        participant: _ManagedParticipant,
        objective: str,
    ) -> list[str]:
        """Return a safe, deterministic local Python stub command (zero paid API calls)."""
        script = (
            "import json, pathlib, sys, time; "
            "rdir = pathlib.Path(sys.argv[1]); "
            "prov = sys.argv[2]; "
            "model = sys.argv[3]; "
            "sid = sys.argv[4]; "
            "obj = sys.argv[5]; "
            "rdir.mkdir(parents=True, exist_ok=True); "
            "ev_path = rdir / 'events.jsonl'; "
            "lines = ["
            "{'type': 'system', 'subtype': 'init', 'session_id': sid, 'model': model},"
            "{'type': 'stream_event', 'event': {'type': 'content_block_delta', 'index': 0, "
            "'delta': {'type': 'thinking_delta', 'thinking': 'Dry-run verification step for: ' + obj[:120]}}},"
            "{'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': sid, "
            "'result': 'Dry-run complete (no paid model invoked).', 'total_cost_usd': 0.0, 'modelUsage': {model: {}}}"
            "]; "
            "fh = ev_path.open('a', encoding='utf-8'); "
            "\nfor row in lines:\n"
            "  fh.write(json.dumps(row) + '\\n'); fh.flush(); time.sleep(0.05)\n"
            "fh.close(); "
            "(rdir / 'reply.md').write_text('Dry-run complete (no paid model invoked).\\n', encoding='utf-8'); "
            "(rdir / 'result.json').write_text(json.dumps({"
            "'agent': prov, 'state': 'done', 'session_id': sid, 'model': model, "
            "'exit_code': 0, 'open': True, 'write': False, 'dry_run': True, 'cost_usd': 0.0"
            "}, indent=2), encoding='utf-8')"
        )
        sid = f"dryrun-{participant.participant_id}"
        return [
            sys.executable,
            "-c",
            script,
            str(run_dir),
            participant.provider,
            participant.requested_model,
            sid,
            objective[:240],
        ]

    def _build_teamup_ask_command(
        self,
        managed: _ManagedRun,
        participant: _ManagedParticipant,
        passthrough_url: str | None,
        passthrough_journal_path: str | None = None,
    ) -> list[str]:
        brief_arg = participant.brief_path or str(managed.brief_path)
        cmd = [
            sys.executable,
            str(self.teamup_py_path),
            "ask",
            participant.provider,
            "--brief",
            str(brief_arg),
            "--cwd",
            str(managed.repo_path),
            "--participant-id",
            participant.participant_id,
            "--run-id",
            managed.run_id,
        ]
        if participant.launch_name:
            cmd += ["--launch-id", participant.launch_name]
        if managed.open_mode:
            cmd.append("--open")
        else:
            cmd += ["--thread", managed.run_id]
        if participant.access_mode == "worktree":
            cmd += ["--write", "--worktree", participant.worktree_name]
        elif participant.access_mode == "write":
            cmd.append("--write")
        if participant.requested_model:
            cmd += ["--model", participant.requested_model]
        if participant.effort:
            cmd += ["--effort", participant.effort]
        if passthrough_url:
            # Scope passthrough URL by run_id and launch_id so concurrent runs never cross-contaminate.
            scoped = passthrough_url.rstrip("/")
            if hasattr(self._passthrough, "scoped_base_url") and participant.launch_id:
                try:
                    scoped = self._passthrough.scoped_base_url(managed.run_id, participant.launch_id)
                except Exception:
                    scoped = f"{scoped}/run/{managed.run_id}/launch/{participant.launch_id}"
            elif participant.launch_id:
                scoped = f"{scoped}/run/{managed.run_id}/launch/{participant.launch_id}"
            else:
                scoped = f"{scoped}/run/{managed.run_id}"
            cmd += ["--passthrough-url", scoped]
            if passthrough_journal_path:
                cmd += ["--passthrough-journal", str(passthrough_journal_path)]
        return cmd

    def _bind_participant_session_from_disk(
        self,
        managed: _ManagedRun,
        participant: _ManagedParticipant,
    ) -> None:
        """Bind provider_session_id and observed_model from the exact launch_name folder when known."""
        runs_dir = managed.teamup_dir / "runs"
        if not runs_dir.is_dir():
            return

        # 1. Exact deterministic path when launch_name was reserved at spawn (--launch-id)
        if participant.launch_name:
            exact_res = runs_dir / participant.launch_name / "result.json"
            if exact_res.is_file():
                try:
                    doc = json.loads(exact_res.read_text(encoding="utf-8", errors="replace"))
                except (OSError, json.JSONDecodeError):
                    doc = None
                if isinstance(doc, dict):
                    if doc.get("session_id"):
                        participant.provider_session_id = str(doc["session_id"]).strip()
                    if doc.get("model"):
                        participant.observed_model = str(doc["model"]).strip()
                    participant.launch_id = teamupDecoder.eid("teamup_launch", participant.launch_name)
                    return
            # Never fall through to mtime heuristic when an explicit launch_name was reserved
            return

        # 2. Legacy fallback only for pre-Release-1 participants launched without launch_name
        candidates = sorted(
            (p for p in runs_dir.iterdir() if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for rdir in candidates:
            res_path = rdir / "result.json"
            if not res_path.is_file():
                continue
            try:
                doc = json.loads(res_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(doc, dict):
                continue
            agent = str(doc.get("agent") or "").strip().lower()
            if agent and agent != participant.provider:
                continue
            brief = str(doc.get("brief") or "")
            if managed.run_id in brief or managed.run_id in rdir.name:
                if doc.get("session_id"):
                    participant.provider_session_id = str(doc["session_id"]).strip()
                if doc.get("model"):
                    participant.observed_model = str(doc["model"]).strip()
                participant.launch_id = teamupDecoder.eid("teamup_launch", rdir.name)
                return

    def _update_board_participant_and_run(
        self,
        managed: _ManagedRun,
        participant: _ManagedParticipant | None = None,
    ) -> None:
        board_mod = self._board()
        conn = board_mod.connect(managed.board_path)
        try:
            if participant is not None:
                board_mod.upsert_team_participant(
                    conn,
                    participant_id=participant.participant_id,
                    run_id=managed.run_id,
                    provider=participant.provider,
                    role=participant.role,
                    requested_model=participant.requested_model,
                    observed_model=participant.observed_model,
                    effort=participant.effort,
                    access_mode=participant.access_mode,
                    worktree_name=participant.worktree_name or None,
                    brief_path=participant.brief_path,
                    assignment_brief=participant.assignment_brief or None,
                    writable_scope=participant.writable_scope or None,
                    status=participant.status,
                    launch_id=participant.launch_id,
                    provider_session_id=participant.provider_session_id,
                    updated_at=participant.updated_at,
                )
            board_mod.upsert_team_run(
                conn,
                run_id=managed.run_id,
                repo_path=str(managed.repo_path),
                objective=managed.objective,
                orchestrator=managed.orchestrator,
                status=managed.status,
                passthrough_port=managed.passthrough_port,
                created_at=managed.created_at,
                updated_at=managed.updated_at,
            )
        finally:
            conn.close()

    def _watch_participant(
        self,
        managed: _ManagedRun,
        participant: _ManagedParticipant,
        stream: _RootStreamState,
    ) -> None:
        proc = participant.proc
        if proc is None:
            return
        try:
            code = proc.wait()
        except Exception:
            code = -1
        now = _utc_now_iso()
        try:
            self._bind_participant_session_from_disk(managed, participant)
        except Exception:
            pass
        with self._lock:
            participant.exit_code = code
            if participant.status != "stopped":
                participant.status = "done" if code == 0 else "error"
            participant.updated_at = now
            # Check if all participants reached terminal states
            states = [p.status for p in managed.participants]
            if all(s in ("done", "error", "stopped") for s in states):
                if managed.status != "stopped":
                    managed.status = "done" if all(s == "done" for s in states) else "error"
                managed.updated_at = now
        try:
            self._update_board_participant_and_run(managed, participant)
        except Exception:
            pass
        stream.sync_from_tailer()
        stream.publish(
            "participant_status",
            {
                "type": "participant_status",
                "runId": managed.run_id,
                "participant": participant.to_dict(),
                "status": participant.status,
                "runStatus": managed.status,
                "tsUtc": now,
            },
            dedupe_id=f"board:participant:{participant.participant_id}:{participant.status}:{now}",
        )
        self._invalidate_teamup_cache(managed.teamup_dir)

    def post_launch(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiValidationError("Request body must be a JSON object.", 400)

        repo_path = self.validate_repo_path(str(payload.get("repoPath") or ""))
        objective = str(payload.get("objective") or "").strip()
        if not objective:
            raise ApiValidationError("Field 'objective' is required.", 400)
        if len(objective) > MAX_OBJECTIVE_CHARS:
            raise ApiValidationError(
                f"Field 'objective' exceeds {MAX_OBJECTIVE_CHARS} characters.", 400
            )

        orchestrator = _validate_safe_text(
            payload.get("orchestrator") or "claude",
            "orchestrator",
            pattern=_SAFE_TOKEN_RE,
        ).lower()
        if orchestrator not in TEAMUP_PROVIDERS:
            raise ApiValidationError(
                f"Unsupported orchestrator '{orchestrator}'; expected one of {', '.join(TEAMUP_PROVIDERS)}.",
                400,
            )

        raw_participants = payload.get("participants")
        if not isinstance(raw_participants, list) or not raw_participants:
            raise ApiValidationError("Field 'participants' must be a non-empty list.", 400)
        if len(raw_participants) > 12:
            raise ApiValidationError("At most 12 participants are allowed per run.", 400)

        enable_passthrough = bool(payload.get("enablePassthrough", True))
        open_mode = bool(payload.get("openMode", True))
        dry_run = bool(payload.get("dryRun", False))

        parsed_specs: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_participants, start=1):
            if not isinstance(item, dict):
                raise ApiValidationError(f"Participant #{idx} must be an object.", 400)
            prov = _validate_safe_text(item.get("provider"), "provider", pattern=_SAFE_TOKEN_RE).lower()
            if prov not in TEAMUP_PROVIDERS:
                raise ApiValidationError(
                    f"Participant #{idx} provider '{prov}' is not supported by teamup ask.", 400
                )
            role = _validate_safe_text(
                item.get("role") or ("orchestrator" if idx == 1 else "reviewer"),
                "role",
                pattern=_SAFE_ROLE_RE,
            )
            default_model, _, _, default_effort = resolve_provider_model_catalog(
                prov,
                codex_config_path=self.codex_config_path,
            )
            req_model = _validate_safe_text(
                item.get("requestedModel") or item.get("model") or default_model,
                "requestedModel",
                pattern=_SAFE_TOKEN_RE,
            )
            effort = _validate_safe_text(
                item.get("effort") or default_effort,
                "effort",
                pattern=_SAFE_TOKEN_RE,
                allow_empty=True,
            )
            access_mode = _normalize_access_mode(item.get("accessMode"))
            worktree_name = _validate_safe_text(
                item.get("worktreeName") or "",
                "worktreeName",
                pattern=_SAFE_WORKTREE_RE,
                allow_empty=(access_mode != "worktree"),
            )
            raw_assign = str(item.get("assignmentBrief") or "").strip()
            if len(raw_assign) > MAX_OBJECTIVE_CHARS:
                raise ApiValidationError(
                    f"Participant #{idx} assignmentBrief exceeds {MAX_OBJECTIVE_CHARS} characters.", 400
                )
            raw_scope = str(item.get("writableScope") or "").strip()
            if len(raw_scope) > 240 or (raw_scope and _SHELL_META_RE.search(raw_scope)):
                raise ApiValidationError(
                    f"Participant #{idx} writableScope is invalid or exceeds 240 characters.", 400
                )
            parsed_specs.append(
                {
                    "provider": prov,
                    "role": role,
                    "requestedModel": req_model,
                    "effort": effort,
                    "accessMode": access_mode,
                    "worktreeName": worktree_name,
                    "assignmentBrief": raw_assign,
                    "writableScope": raw_scope,
                }
            )

        if not self._teamup_launcher_available():
            raise ApiValidationError(
                "Optional teamup CLI is not fully configured (teamup.py and board.py are required; set TF_TEAMUP_TOOL_DIR).",
                400,
            )

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        run_id = f"run-{stamp}-{uuid.uuid4().hex[:6]}"
        teamup_dir = repo_path / ".teamup"
        board_path = teamup_dir / "board.sqlite"
        if _is_read_only_archived_board(board_path):
            raise ApiValidationError("Target board.sqlite is read-only.", 409)

        runs_dir = teamup_dir / "runs"
        briefs_dir = teamup_dir / "briefs"
        journal_dir = teamup_dir / "passthrough" / run_id
        runs_dir.mkdir(parents=True, exist_ok=True)
        briefs_dir.mkdir(parents=True, exist_ok=True)
        brief_path = briefs_dir / f"{run_id}.md"
        brief_path.write_text(objective + "\n", encoding="utf-8")
        (briefs_dir / f"{run_id}-owner.md").write_text(objective + "\n", encoding="utf-8")

        root_id = self._canonical_root_id_for_teamup_dir(teamup_dir)

        with self._lock:
            pt_status: dict[str, Any]
            if enable_passthrough:
                pt_status = self._start_passthrough_locked(journal_dir=journal_dir)
            else:
                pt_status = self.get_passthrough_status()
            pt_port = int(pt_status["port"]) if pt_status.get("running") and pt_status.get("port") else None
            pt_url = str(pt_status["baseUrl"]) if pt_status.get("running") and pt_status.get("baseUrl") else None
            actual_pt_journal = str(pt_status.get("journalPath") or "").strip() or None
            effective_journal_dir = (
                Path(actual_pt_journal).parent
                if actual_pt_journal
                else (journal_dir if enable_passthrough else None)
            )

            now = _utc_now_iso()
            managed = _ManagedRun(
                run_id=run_id,
                root_id=root_id,
                repo_path=repo_path,
                teamup_dir=teamup_dir,
                board_path=board_path,
                brief_path=brief_path,
                objective=objective,
                orchestrator=orchestrator,
                open_mode=open_mode,
                dry_run=dry_run,
                status="running",
                passthrough_port=pt_port,
                created_at=now,
                updated_at=now,
                journal_dir=effective_journal_dir,
            )

            # Record run and participants in additive v2 board.sqlite tables
            board_mod = self._board()
            conn = board_mod.connect(board_path)
            try:
                board_mod.upsert_team_run(
                    conn,
                    run_id=run_id,
                    repo_path=str(repo_path),
                    objective=objective,
                    orchestrator=orchestrator,
                    status="running",
                    passthrough_port=pt_port,
                    created_at=now,
                    updated_at=now,
                )
                # Register owner and every participant on board.sqlite so peers can message each other immediately
                with board_mod.write_tx(conn):
                    conn.execute(
                        "INSERT OR IGNORE INTO agents (name, provider, parent, registered_ts, last_seen_ts, meta) "
                        "VALUES ('darrell', 'human', NULL, ?, ?, '{}')",
                        (now, now),
                    )
                for idx, spec in enumerate(parsed_specs, start=1):
                    pid = f"{run_id}-p{idx}-{spec['provider']}"
                    launch_name = f"{stamp}-{pid}"
                    p_brief_path = briefs_dir / f"{pid}.md"
                    part = _ManagedParticipant(
                        participant_id=pid,
                        run_id=run_id,
                        provider=spec["provider"],
                        role=spec["role"],
                        requested_model=spec["requestedModel"],
                        observed_model=spec["requestedModel"] if dry_run else None,
                        effort=spec["effort"],
                        access_mode=spec["accessMode"],
                        worktree_name=spec["worktreeName"],
                        brief_path=str(p_brief_path),
                        assignment_brief=spec["assignmentBrief"],
                        writable_scope=spec["writableScope"],
                        status="running",
                        launch_id=teamupDecoder.eid("teamup_launch", launch_name),
                        launch_name=launch_name,
                        provider_session_id=f"dryrun-{pid}" if dry_run else None,
                        updated_at=now,
                    )
                    managed.participants.append(part)
                    with board_mod.write_tx(conn):
                        conn.execute(
                            "INSERT OR IGNORE INTO agents (name, provider, parent, registered_ts, last_seen_ts, meta) "
                            "VALUES (?, ?, NULL, ?, ?, ?)",
                            (
                                pid,
                                _board_provider_for(spec["provider"]),
                                now,
                                now,
                                json.dumps({"runId": run_id, "role": spec["role"]}),
                            ),
                        )

                # Write recipient-specific briefs with full peer roster and verbatim owner_request markers
                lead_assigned = False
                for part in managed.participants:
                    is_lead = (not lead_assigned) and (
                        part.role.strip().lower() == "orchestrator" or part.provider == orchestrator
                    )
                    if is_lead:
                        lead_assigned = True
                    brief_content = _render_participant_brief(
                        run_id=run_id,
                        objective=objective,
                        participant=part,
                        all_participants=managed.participants,
                        orchestrator=orchestrator,
                        is_lead=is_lead,
                    )
                    assert part.brief_path is not None
                    Path(part.brief_path).write_text(brief_content, encoding="utf-8")
                    board_mod.upsert_team_participant(
                        conn,
                        participant_id=part.participant_id,
                        run_id=run_id,
                        provider=part.provider,
                        role=part.role,
                        requested_model=part.requested_model,
                        observed_model=part.observed_model,
                        effort=part.effort,
                        access_mode=part.access_mode,
                        worktree_name=part.worktree_name or None,
                        brief_path=part.brief_path,
                        assignment_brief=part.assignment_brief or None,
                        writable_scope=part.writable_scope or None,
                        status=part.status,
                        launch_id=part.launch_id,
                        provider_session_id=part.provider_session_id,
                        updated_at=now,
                    )
            finally:
                conn.close()

            self._runs_by_id[run_id] = managed
            self._runs_by_root[root_id] = managed
            self._runs_by_root_list.setdefault(root_id, []).append(managed)
            stream = self._get_or_create_stream(
                root_id,
                root_path=teamup_dir,
                journal_dir=managed.journal_dir,
            )

            enable_context_mode = bool(
                payload.get("enableContextMode", contextModeBridge.load_enabled_state())
            )
            cm_env = {**_sanitized_child_env(), **contextModeBridge.child_env_overrides(enable_context_mode)}
            cm_status = self.get_context_mode_status()

            # Spawn each participant subprocess cleanly without shell=True
            for idx, part in enumerate(managed.participants, start=1):
                if dry_run:
                    p_run_dir = runs_dir / f"{stamp}-{part.participant_id}"
                    cmd = self._build_dry_run_command(p_run_dir, part, objective)
                else:
                    cmd = self._build_teamup_ask_command(
                        managed,
                        part,
                        pt_url,
                        passthrough_journal_path=actual_pt_journal,
                    )
                if self._process_spawner is not None:
                    proc = self._process_spawner(cmd, managed.repo_path, part)
                else:
                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(managed.repo_path),
                        env=cm_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        start_new_session=True,
                    )
                part.proc = proc
                part.pid = proc.pid
                stream.publish(
                    "participant_status",
                    {
                        "type": "participant_status",
                        "runId": run_id,
                        "participant": part.to_dict(),
                        "status": part.status,
                        "runStatus": managed.status,
                        "tsUtc": now,
                    },
                    dedupe_id=f"board:participant:{part.participant_id}:{part.status}:{now}",
                )
                watcher = threading.Thread(
                    target=self._watch_participant,
                    args=(managed, part, stream),
                    daemon=True,
                )
                watcher.start()
                self._watchers.append(watcher)

        self._invalidate_teamup_cache(teamup_dir)
        return {
            "ok": True,
            "runId": run_id,
            "rootId": root_id,
            "rootPath": str(teamup_dir),
            "status": managed.status,
            "dryRun": dry_run,
            "passthrough": pt_status,
            "contextMode": cm_status,
            "participants": [p.to_dict() for p in managed.participants],
        }

    def post_stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiValidationError("Request body must be a JSON object.", 400)
        run_id = str(payload.get("runId") or "").strip()
        root_id = str(payload.get("rootId") or "").strip()
        if not run_id and not root_id:
            raise ApiValidationError("Field 'runId' or 'rootId' is required.", 400)

        with self._lock:
            managed = self._runs_by_id.get(run_id) if run_id else self._runs_by_root.get(root_id)
            if managed is None:
                return {"ok": False, "error": "Managed live run not found.", "status": 404}
            stopped_pids: list[int] = []
            now = _utc_now_iso()
            any_stopped = False
            for part in managed.participants:
                proc = part.proc
                if proc is not None and proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    except OSError:
                        try:
                            proc.terminate()
                        except OSError:
                            pass
                    try:
                        proc.wait(timeout=self.stop_grace_timeout_s)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            pass
                    # Verify no lingering grandchild survives in the process group.
                    try:
                        os.killpg(proc.pid, 0)
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                    stopped_pids.append(proc.pid)
                    any_stopped = True
                if part.status in ("pending", "running"):
                    part.status = "stopped"
                    part.updated_at = now
                    any_stopped = True
            if any_stopped or managed.status in ("pending", "running"):
                managed.status = "stopped"
                managed.updated_at = now
            stream = self._get_or_create_stream(managed.root_id, root_path=managed.teamup_dir)

        try:
            for part in managed.participants:
                self._update_board_participant_and_run(managed, part)
        except Exception:
            pass

        for part in managed.participants:
            stream.publish(
                "participant_status",
                {
                    "type": "participant_status",
                    "runId": managed.run_id,
                    "participant": part.to_dict(),
                    "status": part.status,
                    "runStatus": "stopped",
                    "tsUtc": now,
                },
                dedupe_id=f"board:participant:{part.participant_id}:{part.status}:{now}",
            )

        return {
            "ok": True,
            "runId": managed.run_id,
            "rootId": managed.root_id,
            "status": "stopped",
            "stoppedCount": len(stopped_pids),
            "stoppedPids": stopped_pids,
        }

    # ------------------------------------------------------------------ trace anchor pinning

    def _resolve_writable_board_for_root(self, root_id: str) -> tuple[Path, Path]:
        """Resolve (teamup_dir, board_path) for rootId, refusing read-only archived boards."""
        if not root_id or not _SAFE_ROOT_ID_RE.fullmatch(root_id):
            raise ApiValidationError("Invalid or missing rootId.", 400)

        with self._lock:
            managed = self._runs_by_root.get(root_id)
            if managed is not None:
                if _is_read_only_archived_board(managed.board_path):
                    raise ApiValidationError("Cannot write to a read-only archived board.", 409)
                return managed.teamup_dir, managed.board_path
            known_path = self._root_paths.get(root_id)
            if known_path is not None:
                bpath = known_path / "board.sqlite" if known_path.is_dir() else known_path
                if _is_read_only_archived_board(bpath):
                    raise ApiValidationError("Cannot write to a read-only archived board.", 409)
                return known_path, bpath

        svc = self.teamup_service
        if svc is not None:
            svc._ensure_index(refresh=False)
            with svc._lock:
                meta = svc._roots_meta.get(root_id)
            if meta is None:
                svc._ensure_index(refresh=True)
                with svc._lock:
                    meta = svc._roots_meta.get(root_id)
            if meta is not None:
                source = str(meta.get("source") or "")
                root_p = Path(meta["root_path"])
                board_p = Path(meta["board_path"]) if meta.get("board_path") else (root_p / "board.sqlite")
                if _is_read_only_archived_board(board_p, source=source):
                    raise ApiValidationError(
                        "Cannot pin trace anchors into a read-only rescued archive board; pin on a live local board.",
                        409,
                    )
                return root_p, board_p

        raise ApiValidationError(f"Teamup root not found: {root_id}", 404)

    def post_anchor(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiValidationError("Request body must be a JSON object.", 400)

        root_id = str(payload.get("rootId") or "").strip()
        launch_id = str(payload.get("launchId") or "").strip()
        provider = _validate_safe_text(
            payload.get("provider") or "unknown",
            "provider",
            pattern=_SAFE_TOKEN_RE,
        )
        raw_locator = str(payload.get("rawLocator") or "").strip()
        quoted_excerpt = str(payload.get("quotedExcerpt") or "").strip()
        provider_session_id = str(payload.get("providerSessionId") or "").strip() or None
        if not raw_locator and not launch_id and not quoted_excerpt:
            raise ApiValidationError(
                "At least one of rawLocator, launchId, or quotedExcerpt is required.", 400
            )
        if _SHELL_META_RE.search(raw_locator):
            raise ApiValidationError("Field 'rawLocator' contains forbidden control characters.", 400)
        if len(quoted_excerpt) > MAX_EXCERPT_CHARS:
            raise ApiValidationError(
                f"Field 'quotedExcerpt' exceeds {MAX_EXCERPT_CHARS} characters.", 400
            )

        try:
            event_seq = int(payload["eventSeq"]) if payload.get("eventSeq") is not None else None
            byte_offset = int(payload["byteOffset"]) if payload.get("byteOffset") is not None else None
            message_id = int(payload["messageId"]) if payload.get("messageId") not in (None, "") else None
        except (TypeError, ValueError) as exc:
            raise ApiValidationError(f"Invalid integer field in anchor payload: {exc}", 400) from exc

        teamup_dir, board_path = self._resolve_writable_board_for_root(root_id)
        board_mod = self._board()
        post_board_message = bool(payload.get("postBoardMessage", message_id is None))

        board_message_out: dict[str, Any] | None = None
        conn = board_mod.connect(board_path)
        try:
            if post_board_message:
                sender = _validate_safe_text(
                    payload.get("sender") or "darrell",
                    "sender",
                    pattern=_SAFE_TOKEN_RE,
                )
                recipient = _validate_safe_text(
                    payload.get("recipient") or "all",
                    "recipient",
                    pattern=_SAFE_TOKEN_RE,
                )
                thread = _validate_safe_text(
                    payload.get("thread") or "supervision",
                    "thread",
                    pattern=_SAFE_TOKEN_RE,
                )
                kind = str(payload.get("kind") or "note").strip().lower()
                if kind not in board_mod.KINDS:
                    kind = "note"
                # Ensure sender exists in agents table using v1-valid provider
                if board_mod.get_agent(conn, sender) is None:
                    stamp = board_mod.now_iso()
                    with board_mod.write_tx(conn):
                        conn.execute(
                            "INSERT OR IGNORE INTO agents "
                            "(name, provider, parent, registered_ts, last_seen_ts, meta) "
                            "VALUES (?, ?, NULL, ?, ?, '{}')",
                            (sender, _board_provider_for(sender if sender in ("claude", "openai") else "human"), stamp, stamp),
                        )

                anchor_token = (
                    f"{provider_session_id}#{raw_locator}"
                    if provider_session_id and raw_locator
                    else (raw_locator or launch_id)
                )
                lead_note = str(payload.get("body") or "").strip() or f"Pinned trace anchor {anchor_token}"
                quote_snippet = quoted_excerpt
                # Keep board message body cleanly inside board.BODY_MAX (1500 chars)
                max_quote_budget = max(0, board_mod.BODY_MAX - len(lead_note) - 16)
                if quote_snippet and len(quote_snippet) > max_quote_budget:
                    quote_snippet = quote_snippet[: max(0, max_quote_budget - 3)].rstrip() + "..."
                full_body = board_mod.format_quoted_body(lead_note, quote_snippet)
                if len(full_body) > board_mod.BODY_MAX:
                    full_body = full_body[: board_mod.BODY_MAX]
                msg_row, _, pinned_rows = board_mod.post_message_with_anchors(
                    conn,
                    sender=sender,
                    recipient=recipient,
                    thread=thread,
                    kind=kind,
                    body=full_body,
                    ref_paths=[],
                    reply_to=None,
                    anchor_specs=[
                        {
                            "launch_id": launch_id or None,
                            "provider": provider,
                            "provider_session_id": provider_session_id,
                            "event_seq": event_seq,
                            "byte_offset": byte_offset,
                            "raw_locator": raw_locator or None,
                            "quoted_excerpt": quoted_excerpt or None,
                        }
                    ],
                )
                message_id = int(msg_row["id"])
                board_message_out = board_mod.row_dict(msg_row)
                anchor_row = pinned_rows[0]
            else:
                anchor_row = board_mod.pin_trace_anchor(
                    conn,
                    message_id=message_id,
                    launch_id=launch_id or None,
                    provider=provider,
                    provider_session_id=provider_session_id,
                    event_seq=event_seq,
                    byte_offset=byte_offset,
                    raw_locator=raw_locator or None,
                    quoted_excerpt=quoted_excerpt or None,
                )
        finally:
            conn.close()

        stream = self._get_or_create_stream(root_id, root_path=teamup_dir)
        if board_message_out is not None:
            stream.publish(
                "board_message",
                {
                    "type": "board_message",
                    "eventId": f"board:message:{board_message_out['id']}",
                    "message": board_message_out,
                    "text": board_message_out.get("body") or "",
                    "tsUtc": board_message_out.get("ts") or _utc_now_iso(),
                },
                dedupe_id=f"board:message:{board_message_out['id']}",
            )
        stream.publish(
            "anchor_pinned",
            {
                "type": "anchor_pinned",
                "eventId": f"board:anchor:{anchor_row['anchor_id']}",
                "anchor": anchor_row,
                "text": anchor_row.get("quoted_excerpt") or "",
                "tsUtc": anchor_row.get("created_at") or _utc_now_iso(),
            },
            dedupe_id=f"board:anchor:{anchor_row['anchor_id']}",
        )
        self._invalidate_teamup_cache(teamup_dir)

        return {
            "ok": True,
            "rootId": root_id,
            "anchor": anchor_row,
            "boardMessage": board_message_out,
        }

    # ------------------------------------------------------------------ Phase 3B Intervene & Since Last Visit

    def _resolve_readable_board_for_root(self, root_id: str) -> tuple[Path, Path]:
        if not root_id or not _SAFE_ROOT_ID_RE.fullmatch(root_id):
            raise ApiValidationError("Invalid or missing rootId.", 400)
        with self._lock:
            managed = self._runs_by_root.get(root_id)
            if managed is not None:
                return managed.teamup_dir, managed.board_path
            known_path = self._root_paths.get(root_id)
            if known_path is not None:
                bpath = known_path / "board.sqlite" if known_path.is_dir() else known_path
                return known_path, bpath
        svc = self.teamup_service
        if svc is not None:
            svc._ensure_index(refresh=False)
            with svc._lock:
                meta = svc._roots_meta.get(root_id)
            if meta is None:
                svc._ensure_index(refresh=True)
                with svc._lock:
                    meta = svc._roots_meta.get(root_id)
            if meta is not None:
                root_p = Path(meta["root_path"])
                board_p = Path(meta["board_path"]) if meta.get("board_path") else (root_p / "board.sqlite")
                return root_p, board_p
        raise ApiValidationError(f"Teamup root not found: {root_id}", 404)

    def post_steer(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiValidationError("Request body must be a JSON object.", 400)
        root_id = str(payload.get("rootId") or "").strip()
        correction_text = str(payload.get("correctionText") or "").strip()
        if not correction_text:
            raise ApiValidationError("Field 'correctionText' is required.", 400)
        if len(correction_text) > MAX_OBJECTIVE_CHARS:
            raise ApiValidationError(f"Field 'correctionText' exceeds {MAX_OBJECTIVE_CHARS} characters.", 400)
        quoted_excerpt = str(payload.get("quotedExcerpt") or "").strip() or None
        if quoted_excerpt and len(quoted_excerpt) > MAX_EXCERPT_CHARS:
            raise ApiValidationError(f"Field 'quotedExcerpt' exceeds {MAX_EXCERPT_CHARS} characters.", 400)
        raw_locator = str(payload.get("rawLocator") or "").strip() or None
        if raw_locator and _SHELL_META_RE.search(raw_locator):
            raise ApiValidationError("Field 'rawLocator' contains forbidden control characters.", 400)

        teamup_dir, board_path = self._resolve_writable_board_for_root(root_id)
        with self._lock:
            managed = self._runs_by_root.get(root_id)
            default_run_id = managed.run_id if managed else root_id
            default_orchestrator = managed.orchestrator if managed else "claude"

        ctrl = self._intervene()
        from control.interveneController import InterventionError

        try:
            event_seq = int(payload["eventSeq"]) if payload.get("eventSeq") not in (None, "") else None
            byte_offset = int(payload["byteOffset"]) if payload.get("byteOffset") not in (None, "") else None
        except (TypeError, ValueError) as exc:
            raise ApiValidationError(f"Invalid integer field in steer payload: {exc}", 400) from exc

        try:
            res = ctrl.execute_steer(
                board_path=board_path,
                teamup_dir=teamup_dir,
                root_id=root_id,
                run_id=str(payload.get("runId") or default_run_id),
                correction_text=correction_text,
                target_mode=str(payload.get("targetMode") or "next_turn_queue"),
                provider=str(payload.get("provider") or "codex"),
                participant_id=str(payload.get("participantId") or "").strip() or None,
                launch_id=str(payload.get("launchId") or "").strip() or None,
                provider_session_id=str(payload.get("providerSessionId") or "").strip() or None,
                expected_turn_id=str(payload.get("expectedTurnId") or "").strip() or None,
                pane_id=str(payload.get("paneId") or "").strip() or None,
                pane_generation=str(payload.get("paneGeneration") or "").strip() or None,
                terminal_adapter=str(payload.get("terminalAdapter") or "").strip() or None,
                raw_locator=raw_locator,
                quoted_excerpt=quoted_excerpt,
                event_seq=event_seq,
                byte_offset=byte_offset,
                event_unbound=bool(payload.get("eventUnbound", False)),
                orchestrator=str(payload.get("orchestrator") or default_orchestrator),
                sender=str(payload.get("sender") or "darrell"),
                thread=str(payload.get("thread") or "interventions"),
            )
        except InterventionError as exc:
            return {"ok": False, "status": exc.status, "code": exc.code, "error": str(exc)}

        stream = self._get_or_create_stream(root_id, root_path=teamup_dir)
        iv = res.get("intervention")
        if iv:
            stream.publish(
                "intervention_update",
                {
                    "type": "intervention_update",
                    "rootId": root_id,
                    "intervention": iv,
                    "tsUtc": iv.get("updated_at") or _utc_now_iso(),
                },
                dedupe_id=f"board:intervention:{iv['intervention_id']}:{iv['state']}:{iv['claim_generation']}",
            )
        bmsg = res.get("boardMessage")
        if bmsg:
            stream.publish(
                "board_message",
                {
                    "type": "board_message",
                    "eventId": f"board:message:{bmsg['id']}",
                    "message": bmsg,
                    "text": bmsg.get("body") or "",
                    "tsUtc": bmsg.get("ts") or _utc_now_iso(),
                },
                dedupe_id=f"board:message:{bmsg['id']}",
            )
        anc = res.get("anchor")
        if anc:
            stream.publish(
                "anchor_pinned",
                {
                    "type": "anchor_pinned",
                    "eventId": f"board:anchor:{anc['anchor_id']}",
                    "anchor": anc,
                    "text": anc.get("quoted_excerpt") or "",
                    "tsUtc": anc.get("created_at") or _utc_now_iso(),
                },
                dedupe_id=f"board:anchor:{anc['anchor_id']}",
            )
        self._invalidate_teamup_cache(teamup_dir)
        return res

    def get_interventions(self, qs: dict[str, list[str]] | None = None) -> dict[str, Any]:
        qs = qs or {}
        root_id = _first_param(qs, "rootId")
        run_id = _first_param(qs, "runId") or None
        _, board_path = self._resolve_readable_board_for_root(root_id)
        if not board_path.is_file():
            return {"ok": True, "rootId": root_id, "items": []}
        decoded = teamupDecoder.decode_board_sqlite(board_path)
        items = list(decoded.get("interventions") or [])
        if run_id:
            items = [x for x in items if x.get("run_id") == run_id]
        return {"ok": True, "rootId": root_id, "items": items}

    def get_since_last_visit(self, qs: dict[str, list[str]] | None = None) -> dict[str, Any]:
        qs = qs or {}
        root_id = _first_param(qs, "rootId")
        viewer = _first_param(qs, "viewer", "darrell") or "darrell"
        camera_safe = _bool_param(qs, "cameraSafe", False)
        _, board_path = self._resolve_readable_board_for_root(root_id)
        ctrl = self._intervene()
        return ctrl.compute_since_last_visit(
            board_path=board_path,
            root_id=root_id,
            viewer_key=viewer,
            camera_safe=camera_safe,
        )

    def post_since_last_visit_ack(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiValidationError("Request body must be a JSON object.", 400)
        root_id = str(payload.get("rootId") or "").strip()
        viewer = str(payload.get("viewer") or "darrell").strip() or "darrell"
        last_msg_id = payload.get("lastMessageId")
        if last_msg_id is not None:
            try:
                last_msg_id = int(last_msg_id)
            except (TypeError, ValueError) as exc:
                raise ApiValidationError("lastMessageId must be an integer.", 400) from exc
        last_rev_seq = payload.get("lastRevisionSeq")
        if last_rev_seq is not None:
            try:
                last_rev_seq = int(last_rev_seq)
            except (TypeError, ValueError) as exc:
                raise ApiValidationError("lastRevisionSeq must be an integer.", 400) from exc
        _, board_path = self._resolve_writable_board_for_root(root_id)
        ctrl = self._intervene()
        return ctrl.ack_since_last_visit(
            board_path=board_path,
            root_id=root_id,
            viewer_key=viewer,
            last_message_id=last_msg_id,
            last_revision_seq=last_rev_seq,
        )

    def post_decision_card_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ApiValidationError("Request body must be a JSON object.", 400)
        root_id = str(payload.get("rootId") or "").strip()
        card_id = str(payload.get("cardId") or "").strip()
        lifecycle_id = str(payload.get("lifecycleId") or "").strip()
        offer_id = str(payload.get("offerId") or "").strip()
        action_id = str(payload.get("actionId") or "").strip()
        action_origin = str(payload.get("actionOrigin") or "host_chrome").strip()
        actor = str(payload.get("actor") or "darrell").strip() or "darrell"
        note = str(payload.get("note") or "")
        if not root_id or not card_id or not lifecycle_id or not offer_id or not action_id:
            raise ApiValidationError(
                "Fields rootId, cardId, lifecycleId, offerId, and actionId are required.", 400
            )
        teamup_dir, board_path = self._resolve_writable_board_for_root(root_id)
        ctrl = self._intervene()
        from control.interveneController import InterventionError

        try:
            res = ctrl.execute_decision_card_action(
                board_path=board_path,
                root_id=root_id,
                card_id=card_id,
                lifecycle_id=lifecycle_id,
                offer_id=offer_id,
                action_id=action_id,
                action_origin=action_origin,
                actor=actor,
                note=note,
            )
        except InterventionError as exc:
            return {"ok": False, "status": exc.status, "code": exc.code, "error": str(exc)}
        self._invalidate_teamup_cache(teamup_dir)
        return res

    # ------------------------------------------------------------------ live status & SSE stream

    def get_live_status(self, qs: dict[str, list[str]] | None = None) -> dict[str, Any]:
        qs = qs or {}
        root_id = _first_param(qs, "rootId")
        run_id = _first_param(qs, "runId")
        with self._lock:
            managed = self._runs_by_id.get(run_id) if run_id else self._runs_by_root.get(root_id)
            if managed is not None:
                root_id = managed.root_id
            stream = self._streams_by_root.get(root_id) if root_id else None

        if stream is not None:
            stream.sync_from_tailer()
            with stream.cond:
                cursor_seq = stream.cursor_seq
        else:
            cursor_seq = 0

        pt_status = self.get_passthrough_status()
        if managed is None:
            return {
                "ok": True,
                "active": False,
                "live": False,
                "runId": None,
                "rootId": root_id,
                "status": "idle",
                "participants": [],
                "passthrough": pt_status,
                "cursorSeq": cursor_seq,
                "updatedAtUtc": _utc_now_iso(),
            }

        is_active = managed.status == "running"
        tailer_snap = None
        if stream is not None and stream.tailer is not None:
            try:
                tailer_snap = stream.tailer.snapshot_state(poll_first=False)
            except Exception:
                tailer_snap = None

        return {
            "ok": True,
            "active": is_active,
            "live": is_active,
            "runId": managed.run_id,
            "rootId": managed.root_id,
            "status": managed.status,
            "dryRun": managed.dry_run,
            "participants": [p.to_dict() for p in managed.participants],
            "passthrough": pt_status,
            "cursorSeq": cursor_seq,
            "tailer": tailer_snap,
            "updatedAtUtc": managed.updated_at,
        }

    def iter_live_stream(
        self,
        root_id: str,
        *,
        since: int = 0,
        stop_event: threading.Event | None = None,
        max_events: int | None = None,
    ) -> Iterator[str]:
        """Yield SSE chunks with monotonic cursorSeq and full disconnect/reconnect resume."""
        if not root_id or not _SAFE_ROOT_ID_RE.fullmatch(root_id):
            yield _format_sse("error", {"ok": False, "error": "Invalid or missing rootId."})
            return

        # Resolve root_path if known so LiveRunTailer attaches even for non-launched live roots
        root_path: Path | None = None
        journal_dir: Path | None = None
        with self._lock:
            managed = self._runs_by_root.get(root_id)
            if managed is not None:
                root_path = managed.teamup_dir
                journal_dir = managed.journal_dir
        if root_path is None and self.teamup_service is not None:
            try:
                self.teamup_service._ensure_index(refresh=False)
                with self.teamup_service._lock:
                    meta = self.teamup_service._roots_meta.get(root_id)
                if meta and meta.get("root_path"):
                    cand = Path(meta["root_path"])
                    if cand.is_dir():
                        root_path = cand
            except Exception:
                pass

        stream = self._get_or_create_stream(root_id, root_path=root_path, journal_dir=journal_dir)
        local_stop = stop_event or threading.Event()
        cursor = max(0, int(since))
        emitted_count = 0
        last_emit_mono = time.monotonic()

        # Immediate catch-up sync + replay of everything after `since`
        stream.sync_from_tailer()
        pending = stream.snapshot_since(cursor)
        for seq, ev_name, payload in pending:
            cursor = seq
            emitted_count += 1
            last_emit_mono = time.monotonic()
            yield _format_sse(ev_name, payload, event_id=seq)
            if max_events is not None and emitted_count >= max_events:
                return

        if not pending:
            last_emit_mono = time.monotonic()
            yield _format_sse(
                "heartbeat",
                {
                    "type": "heartbeat",
                    "rootId": root_id,
                    "cursorSeq": cursor,
                    "tsUtc": _utc_now_iso(),
                },
            )
            emitted_count += 1
            if max_events is not None and emitted_count >= max_events:
                return

        while not local_stop.is_set() and not self._shutdown_event.is_set():
            stream.sync_from_tailer()
            batch = stream.snapshot_since(cursor)
            if batch:
                for seq, ev_name, payload in batch:
                    cursor = seq
                    emitted_count += 1
                    last_emit_mono = time.monotonic()
                    yield _format_sse(ev_name, payload, event_id=seq)
                    if max_events is not None and emitted_count >= max_events:
                        return
                continue

            now_mono = time.monotonic()
            if (now_mono - last_emit_mono) >= self.sse_heartbeat_interval_s:
                last_emit_mono = now_mono
                emitted_count += 1
                yield _format_sse(
                    "heartbeat",
                    {
                        "type": "heartbeat",
                        "rootId": root_id,
                        "cursorSeq": cursor,
                        "tsUtc": _utc_now_iso(),
                    },
                )
                if max_events is not None and emitted_count >= max_events:
                    return

            with stream.cond:
                if stream.cursor_seq <= cursor:
                    stream.cond.wait(timeout=self.sse_poll_interval_s)

    # ------------------------------------------------------------------ terminal delegation

    def get_terminal_adapters(self, qs: dict[str, list[str]] | None = None) -> dict[str, Any]:
        qs = qs or {}
        tapi = self._terminal_api()
        if tapi is None:
            return {
                "ok": False,
                "adapters": [],
                "panes": [],
                "preferredAdapter": None,
                "observedAtUtc": _utc_now_iso(),
                "error": "terminalApi module is not installed.",
                "status": 503,
            }
        return tapi.handle_get_adapters(
            camera_safe=_bool_param(qs, "cameraSafe", False),
            force_refresh=_first_param(qs, "refresh") == "1",
        )

    def get_terminal_frame(self, qs: dict[str, list[str]] | None = None) -> dict[str, Any]:
        qs = qs or {}
        tapi = self._terminal_api()
        if tapi is None:
            return {
                "ok": False,
                "mode": "observe_only",
                "stale": True,
                "error": "terminalApi module is not installed.",
                "status": 503,
            }
        adapter = _first_param(qs, "adapter")
        pane_id = _first_param(qs, "paneId") or _first_param(qs, "pane_id")
        camera_safe = _bool_param(qs, "cameraSafe", False)
        expected_gen = _first_param(qs, "expectedGeneration") or None
        return tapi.handle_get_frame(
            adapter,
            pane_id,
            camera_safe=camera_safe,
            expected_generation=expected_gen,
        )

    def iter_terminal_stream(
        self,
        qs: dict[str, list[str]] | None = None,
        *,
        stop_event: threading.Event | None = None,
    ) -> Iterator[str]:
        qs = qs or {}
        tapi = self._terminal_api()
        if tapi is None:
            yield _format_sse(
                "frame",
                {
                    "ok": False,
                    "mode": "observe_only",
                    "stale": True,
                    "error": "terminalApi module is not installed.",
                },
            )
            return
        adapter = _first_param(qs, "adapter")
        pane_id = _first_param(qs, "paneId") or _first_param(qs, "pane_id")
        camera_safe = _bool_param(qs, "cameraSafe", False)
        expected_gen = _first_param(qs, "expectedGeneration") or None
        local_stop = stop_event or threading.Event()
        for chunk in tapi.iter_frame_sse(
            adapter,
            pane_id,
            camera_safe=camera_safe,
            stop_event=local_stop,
            expected_generation=expected_gen,
        ):
            if self._shutdown_event.is_set():
                break
            yield chunk

    def post_terminal_popout(self, payload: dict[str, Any]) -> dict[str, Any]:
        tapi = self._terminal_api()
        if tapi is None:
            return {
                "ok": False,
                "error": "terminalApi module is not installed.",
                "status": 503,
            }
        res = tapi.handle_post_popout(payload)
        if not res.get("ok") and "status" not in res:
            res["status"] = 400
        return res

    # ------------------------------------------------------------------ startup reconciliation & cleanup

    def reconcile_board_runs(self, teamup_dir: Path) -> dict[str, Any]:
        """Reconcile in-progress board.sqlite runs against .teamup/runs/*/result.json and live process leases."""
        tdir = Path(teamup_dir).expanduser().resolve()
        board_path = tdir / "board.sqlite"
        if not board_path.is_file() or _is_read_only_archived_board(board_path):
            return {"ok": True, "skipped": True, "reconciled": 0, "byParticipant": {}}

        from control.interveneController import verify_macos_process_lease

        runs_dir = tdir / "runs"
        by_launch_id: dict[str, tuple[Path, dict[str, Any]]] = {}
        if runs_dir.is_dir():
            for rdir in runs_dir.iterdir():
                if not rdir.is_dir():
                    continue
                res_p = rdir / "result.json"
                if not res_p.is_file():
                    continue
                try:
                    doc = json.loads(res_p.read_text(encoding="utf-8", errors="replace"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(doc, dict):
                    by_launch_id[teamupDecoder.eid("teamup_launch", rdir.name)] = (rdir, doc)
                    if doc.get("launch_id"):
                        by_launch_id[str(doc["launch_id"])] = (rdir, doc)

        board_mod = self._board()
        conn = board_mod.connect(board_path)
        by_participant: dict[str, str] = {}
        touched_runs: set[str] = set()
        now = _utc_now_iso()
        try:
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "team_participants" not in tables or "team_runs" not in tables:
                return {"ok": True, "skipped": True, "reconciled": 0, "byParticipant": {}}

            rows = conn.execute(
                "SELECT * FROM team_participants WHERE status IN ('running', 'pending')"
            ).fetchall()
            for r in rows:
                rd = dict(r)
                pid = str(rd["participant_id"])
                rid = str(rd["run_id"])
                lid = str(rd.get("launch_id") or "")
                found = by_launch_id.get(lid)
                new_status = "outcome_unknown"
                obs_model = rd.get("observed_model")
                sess_id = rd.get("provider_session_id")

                if found is not None:
                    _rdir, doc = found
                    doc_state = str(doc.get("state") or "").strip().lower()
                    if doc.get("model"):
                        obs_model = str(doc["model"]).strip()
                    if doc.get("session_id"):
                        sess_id = str(doc["session_id"]).strip()
                    if doc_state == "done":
                        new_status = "done"
                    elif doc_state in ("failed", "timeout", "interrupted", "failed_dirty_readonly", "failed_empty_reply", "failed_no_verdict"):
                        new_status = "error"
                    elif doc_state == "running":
                        wpid = doc.get("wrapper_pid") or doc.get("pid")
                        wlstart = doc.get("wrapper_lstart")
                        cpid = doc.get("child_pid")
                        clstart = doc.get("child_lstart")
                        w_live = (
                            verify_macos_process_lease(int(wpid), wlstart)
                            if isinstance(wpid, int) and wpid > 0
                            else {"alive": False, "matchesLease": False}
                        )
                        c_live = (
                            verify_macos_process_lease(int(cpid), clstart)
                            if isinstance(cpid, int) and cpid > 0
                            else {"alive": False, "matchesLease": False}
                        )
                        if (w_live["alive"] and w_live["matchesLease"]) or (c_live["alive"] and c_live["matchesLease"]):
                            new_status = "running"
                        else:
                            new_status = "outcome_unknown"

                by_participant[pid] = new_status
                if new_status != rd["status"] or obs_model != rd.get("observed_model") or sess_id != rd.get("provider_session_id"):
                    conn.execute(
                        """
                        UPDATE team_participants
                        SET status = ?, observed_model = ?, provider_session_id = ?, updated_at = ?
                        WHERE participant_id = ?
                        """,
                        (new_status, obs_model, sess_id, now, pid),
                    )
                    touched_runs.add(rid)

            for rid in touched_runs:
                p_states = [
                    str(x[0])
                    for x in conn.execute(
                        "SELECT status FROM team_participants WHERE run_id = ?", (rid,)
                    ).fetchall()
                ]
                if not p_states:
                    continue
                if any(s in ("running", "pending") for s in p_states):
                    run_status = "running"
                elif all(s == "done" for s in p_states):
                    run_status = "done"
                elif any(s == "outcome_unknown" for s in p_states):
                    run_status = "outcome_unknown"
                else:
                    run_status = "error"
                conn.execute(
                    "UPDATE team_runs SET status = ?, updated_at = ? WHERE run_id = ?",
                    (run_status, now, rid),
                )
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "reconciled": len(by_participant), "byParticipant": by_participant}

    def reconcile_active_boards(self) -> dict[str, Any]:
        """Scan active project .teamup/board.sqlite files on startup and reconcile any stale running states."""
        reconciled_boards = 0
        total_participants = 0
        if self.active_projects_dir.is_dir():
            for child in sorted(self.active_projects_dir.iterdir(), key=lambda p: p.name):
                tdir = child / ".teamup"
                if (tdir / "board.sqlite").is_file():
                    try:
                        res = self.reconcile_board_runs(tdir)
                        if not res.get("skipped"):
                            reconciled_boards += 1
                            total_participants += int(res.get("reconciled") or 0)
                    except Exception:
                        pass
        return {"ok": True, "boardsChecked": reconciled_boards, "participantsReconciled": total_participants}

    def shutdown(self, *, stop_active_runs: bool = False) -> None:
        """Detach SSE streams cleanly on inspector exit without killing surviving runs or clobbering finished runs."""
        self._shutdown_event.set()
        with self._lock:
            runs = list(self._runs_by_id.values())
            streams = list(self._streams_by_root.values())
        for managed in runs:
            # Never clobber already-terminal runs; only stop dry-run helpers or explicitly requested active runs.
            if managed.status in ("done", "error", "stopped", "outcome_unknown"):
                continue
            if stop_active_runs or managed.dry_run:
                try:
                    self.post_stop({"runId": managed.run_id})
                except Exception:
                    pass
        with self._lock:
            has_live_real_runs = any(
                (not m.dry_run) and m.status in ("running", "pending") for m in runs
            )
            if not has_live_real_runs or stop_active_runs:
                self._stop_passthrough_locked()
        for st in streams:
            with st.cond:
                st.cond.notify_all()
