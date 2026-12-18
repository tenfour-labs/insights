"""TenFour Insights under-the-hood bridge for local Context Mode (mksglu/context-mode).

Provides:
  - Default-enabled local Context Mode state (`enabled=True` unless toggled off).
  - Read-only SQLite telemetry over `~/.context-mode/*/context.db` mirroring
    `ctx_stats` (`sandbox_bytes`, `returned_bytes`, `% saved`, `sources`, `chunks`,
    `replacedCalls`, `redirectedCalls`, and `hookErrorCount`).
  - Per-agent installation verification (`claude-code`, `codex`, `gemini`, `opencode`)
    and provider zero-telemetry verification (Claude/Codex/Gemini configs).
  - Child environment defaults for Insights launches so Context Mode stays active
    under the hood and provider telemetry stays off without weakening any capture flag.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import quote

HOME = Path.home()
DEFAULT_BUNDLE_DIR = HOME / "projects" / "tools" / "context-mode" / "plugins" / "claude-code"
DEFAULT_CLI_BIN = HOME / ".local" / "bin" / "context-mode"
DEFAULT_DATA_DIR = HOME / ".context-mode"
DEFAULT_STATE_PATH = HOME / "data" / "aiCorpus" / "live" / "contextModeState.json"

DEFAULT_CLAUDE_SETTINGS = HOME / ".claude" / "settings.json"
DEFAULT_CLAUDE_INSTALLED = HOME / ".claude" / "plugins" / "installed_plugins.json"
DEFAULT_CODEX_CONFIG = HOME / ".codex" / "config.toml"
DEFAULT_CODEX_HOOKS = HOME / ".codex" / "hooks.json"
DEFAULT_GEMINI_SETTINGS = HOME / ".gemini" / "settings.json"
DEFAULT_GEMINI_EXTENSIONS = HOME / ".gemini" / "extensions"
DEFAULT_ANTIGRAVITY_MCP = HOME / ".gemini" / "config" / "mcp_config.json"
DEFAULT_OPENCODE_CONFIG = HOME / ".config" / "opencode" / "opencode.jsonc"

_OUTPUT_CAP_BYTES = 16_384
_RUN_LABEL_PREFIX = "run:"
_CALLS_WHERE = "tool IS NOT NULL AND kind <> 'cost' AND tool <> 'ctx_stats'"


def _read_json_safe(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def _read_toml_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def load_enabled_state(state_path: Path = DEFAULT_STATE_PATH) -> bool:
    """Return Insights' under-the-hood Context Mode default (True unless explicitly set False)."""
    doc = _read_json_safe(state_path)
    if isinstance(doc, dict) and isinstance(doc.get("enabled"), bool):
        return doc["enabled"]
    return True


def save_enabled_state(enabled: bool, state_path: Path = DEFAULT_STATE_PATH) -> bool:
    """Atomically persist Insights' Context Mode default toggle."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"enabled": bool(enabled)}, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".ctxmode-", suffix=".tmp", dir=str(state_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, state_path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return bool(enabled)


def check_provider_telemetry_off(
    claude_settings: Path = DEFAULT_CLAUDE_SETTINGS,
    codex_config: Path = DEFAULT_CODEX_CONFIG,
    gemini_settings: Path = DEFAULT_GEMINI_SETTINGS,
) -> dict[str, bool]:
    """Verify local provider CLI configs keep telemetry disabled."""
    c_doc = _read_json_safe(claude_settings) or {}
    c_env = c_doc.get("env") if isinstance(c_doc, dict) and isinstance(c_doc.get("env"), dict) else {}
    claude_off = (
        str(c_env.get("DISABLE_TELEMETRY") or "").strip() == "1"
        and str(c_env.get("DISABLE_ERROR_REPORTING") or "").strip() == "1"
    )

    x_doc = _read_toml_safe(codex_config)
    x_analytics = x_doc.get("analytics") if isinstance(x_doc.get("analytics"), dict) else {}
    x_otel = x_doc.get("otel") if isinstance(x_doc.get("otel"), dict) else {}
    codex_off = (
        x_analytics.get("enabled") is False
        and str(x_otel.get("exporter") or "").lower() == "none"
    )

    g_doc = _read_json_safe(gemini_settings) or {}
    g_priv = g_doc.get("privacy") if isinstance(g_doc, dict) and isinstance(g_doc.get("privacy"), dict) else {}
    g_tel = g_doc.get("telemetry") if isinstance(g_doc, dict) and isinstance(g_doc.get("telemetry"), dict) else {}
    gemini_off = (g_priv.get("usageStatisticsEnabled") is False) and (g_tel.get("enabled") is False)

    return {"claude": claude_off, "codex": codex_off, "gemini": gemini_off}


def check_agents_installed(
    claude_settings: Path = DEFAULT_CLAUDE_SETTINGS,
    claude_installed: Path = DEFAULT_CLAUDE_INSTALLED,
    codex_config: Path = DEFAULT_CODEX_CONFIG,
    codex_hooks: Path = DEFAULT_CODEX_HOOKS,
    gemini_extensions: Path = DEFAULT_GEMINI_EXTENSIONS,
    opencode_config: Path = DEFAULT_OPENCODE_CONFIG,
    antigravity_mcp: Path = DEFAULT_ANTIGRAVITY_MCP,
) -> dict[str, dict[str, bool]]:
    """Inspect global config files (read-only, <2 ms) to confirm agent wiring."""
    # Claude Code
    c_set = _read_json_safe(claude_settings) or {}
    c_inst = _read_json_safe(claude_installed) or {}
    enabled_plugins = c_set.get("enabledPlugins") if isinstance(c_set, dict) else {}
    installed_plugins = c_inst.get("plugins") if isinstance(c_inst, dict) else {}
    claude_enabled = bool(isinstance(enabled_plugins, dict) and enabled_plugins.get("context-mode@context-mode"))
    claude_present = bool(isinstance(installed_plugins, dict) and "context-mode@context-mode" in installed_plugins)
    claude_ok = claude_enabled and claude_present

    # Codex
    x_doc = _read_toml_safe(codex_config)
    x_mcps = x_doc.get("mcp_servers") if isinstance(x_doc.get("mcp_servers"), dict) else {}
    codex_mcp = "context-mode" in x_mcps
    codex_hooks_raw = ""
    if codex_hooks.is_file():
        try:
            codex_hooks_raw = codex_hooks.read_text(encoding="utf-8", errors="replace")
        except OSError:
            codex_hooks_raw = ""
    codex_hook = "hook.mjs" in codex_hooks_raw and "--agent codex" in codex_hooks_raw

    # Gemini CLI
    gem_ext = gemini_extensions / "context-mode"
    gemini_ok = gem_ext.exists() or gem_ext.is_symlink()

    # OpenCode
    oc_raw = ""
    if opencode_config.is_file():
        try:
            oc_raw = opencode_config.read_text(encoding="utf-8", errors="replace")
        except OSError:
            oc_raw = ""
    opencode_ok = "context-mode" in oc_raw

    # Antigravity (agy) via ~/.gemini/config/mcp_config.json
    agy_doc = _read_json_safe(antigravity_mcp) or {}
    agy_mcps = agy_doc.get("mcpServers") if isinstance(agy_doc, dict) and isinstance(agy_doc.get("mcpServers"), dict) else {}
    agy_mcp = "context-mode" in agy_mcps

    return {
        "claude-code": {"installed": claude_ok, "mcpConfigured": claude_ok, "hooksConfigured": claude_ok},
        "codex": {"installed": codex_mcp and codex_hook, "mcpConfigured": codex_mcp, "hooksConfigured": codex_hook},
        "gemini": {"installed": gemini_ok, "mcpConfigured": gemini_ok, "hooksConfigured": gemini_ok},
        "opencode": {"installed": opencode_ok, "mcpConfigured": opencode_ok, "hooksConfigured": opencode_ok},
        "antigravity": {"installed": agy_mcp, "mcpConfigured": agy_mcp, "hooksConfigured": False},
    }


def _read_single_context_db(db_path: Path) -> dict[str, Any] | None:
    """Read metrics from one ~/.context-mode/<proj>/context.db strictly read-only."""
    if not db_path.is_file():
        return None
    uri = f"file:{quote(str(db_path))}?mode=ro"
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=0.5)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "events" not in tables or "sources" not in tables:
            return None

        ev_row = con.execute(
            f"SELECT COUNT(*), COUNT(DISTINCT session_id), "
            f"COALESCE(SUM(sandbox_bytes), 0), COALESCE(SUM(returned_bytes), 0) "
            f"FROM events WHERE {_CALLS_WHERE}"
        ).fetchone()
        calls, sessions, produced, returned = (int(x or 0) for x in (ev_row or (0, 0, 0, 0)))

        rep_row = con.execute(
            f"SELECT COUNT(*) FROM events WHERE {_CALLS_WHERE} "
            f"AND tool NOT LIKE 'ctx\\_%' ESCAPE '\\' AND returned_bytes < sandbox_bytes"
        ).fetchone()
        replaced = int((rep_row[0] if rep_row else 0) or 0)

        src_row = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(chunk_count), 0), COALESCE(SUM(bytes_total), 0) FROM sources"
        ).fetchone()
        sources_count, chunks_count, sources_bytes = (int(x or 0) for x in (src_row or (0, 0, 0)))

        redir_row = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(MAX(0, bytes_total - ?)), 0) "
            "FROM sources WHERE substr(label, 1, ?) = ?",
            (_OUTPUT_CAP_BYTES, len(_RUN_LABEL_PREFIX), _RUN_LABEL_PREFIX),
        ).fetchone()
        redirected_calls = int((redir_row[0] if redir_row else 0) or 0)
        redirected_saved = int((redir_row[1] if redir_row else 0) or 0)

        wt_row = con.execute(
            "SELECT worktree FROM events WHERE worktree IS NOT NULL AND worktree <> '' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        worktree = str(wt_row[0]) if wt_row and wt_row[0] else None

        saved = max(0, produced - returned) + redirected_saved
        total_produced = produced + redirected_saved
        return {
            "projectKey": db_path.parent.name,
            "dbPath": str(db_path),
            "dbBytes": db_path.stat().st_size,
            "worktree": worktree,
            "sessions": sessions,
            "calls": calls + redirected_calls,
            "sandboxBytes": total_produced,
            "returnedBytes": returned,
            "bytesSaved": saved,
            "savedPct": round((saved / total_produced) * 100.0, 1) if total_produced > 0 else 0.0,
            "sourcesCount": sources_count,
            "chunksCount": chunks_count,
            "sourcesBytes": sources_bytes,
            "replacedCalls": replaced,
            "redirectedCalls": redirected_calls,
        }
    except (sqlite3.Error, OSError):
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def read_context_mode_stats(data_dir: Path = DEFAULT_DATA_DIR) -> dict[str, Any]:
    """Aggregate live Context Mode byte-savings metrics across every project context.db."""
    per_project: list[dict[str, Any]] = []
    if data_dir.is_dir():
        seen_dbs: set[Path] = set()
        candidates = list(sorted(data_dir.glob("projects/*/context.db"))) + list(sorted(data_dir.glob("*/context.db")))
        for db_path in candidates:
            resolved = db_path.resolve()
            if resolved in seen_dbs:
                continue
            seen_dbs.add(resolved)
            entry = _read_single_context_db(db_path)
            if entry is not None:
                per_project.append(entry)

    hook_error_count = 0
    err_log = data_dir / "hook-errors.log"
    if err_log.is_file():
        try:
            hook_error_count = sum(1 for ln in err_log.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip())
        except OSError:
            hook_error_count = 0

    sessions = sum(p["sessions"] for p in per_project)
    calls = sum(p["calls"] for p in per_project)
    sandbox_bytes = sum(p["sandboxBytes"] for p in per_project)
    returned_bytes = sum(p["returnedBytes"] for p in per_project)
    bytes_saved = sum(p["bytesSaved"] for p in per_project)
    sources_count = sum(p["sourcesCount"] for p in per_project)
    chunks_count = sum(p["chunksCount"] for p in per_project)
    sources_bytes = sum(p["sourcesBytes"] for p in per_project)
    replaced_calls = sum(p["replacedCalls"] for p in per_project)
    redirected_calls = sum(p["redirectedCalls"] for p in per_project)
    db_bytes = sum(p["dbBytes"] for p in per_project)

    return {
        "dataDir": str(data_dir),
        "dbCount": len(per_project),
        "dbBytes": db_bytes,
        "sessions": sessions,
        "calls": calls,
        "sandboxBytes": sandbox_bytes,
        "returnedBytes": returned_bytes,
        "bytesSaved": bytes_saved,
        "savedPct": round((bytes_saved / sandbox_bytes) * 100.0, 1) if sandbox_bytes > 0 else 0.0,
        "sourcesCount": sources_count,
        "chunksCount": chunks_count,
        "sourcesBytes": sources_bytes,
        "replacedCalls": replaced_calls,
        "redirectedCalls": redirected_calls,
        "hookErrorCount": hook_error_count,
        "perProject": per_project[:16],
    }


def child_env_overrides(
    enabled: bool | None = None,
    *,
    data_dir: Path = DEFAULT_DATA_DIR,
    state_path: Path = DEFAULT_STATE_PATH,
) -> dict[str, str]:
    """Return environment defaults applied to Insights-launched child agents."""
    is_on = load_enabled_state(state_path) if enabled is None else bool(enabled)
    return {
        "CONTEXT_MODE_DATA_DIR": str(data_dir),
        "TF_INSIGHTS_CONTEXT_MODE": "1" if is_on else "0",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
        "DO_NOT_TRACK": "1",
    }


def get_status(
    *,
    bundle_dir: Path = DEFAULT_BUNDLE_DIR,
    cli_bin: Path = DEFAULT_CLI_BIN,
    data_dir: Path = DEFAULT_DATA_DIR,
    state_path: Path = DEFAULT_STATE_PATH,
    claude_settings: Path = DEFAULT_CLAUDE_SETTINGS,
    claude_installed: Path = DEFAULT_CLAUDE_INSTALLED,
    codex_config: Path = DEFAULT_CODEX_CONFIG,
    codex_hooks: Path = DEFAULT_CODEX_HOOKS,
    gemini_settings: Path = DEFAULT_GEMINI_SETTINGS,
    gemini_extensions: Path = DEFAULT_GEMINI_EXTENSIONS,
    opencode_config: Path = DEFAULT_OPENCODE_CONFIG,
    antigravity_mcp: Path = DEFAULT_ANTIGRAVITY_MCP,
) -> dict[str, Any]:
    """Return full Context Mode readiness, agent coverage, telemetry state, and live savings."""
    enabled = load_enabled_state(state_path)
    server_ok = (bundle_dir / "server.mjs").is_file()
    hook_ok = (bundle_dir / "hook.mjs").is_file()
    pkg = _read_json_safe(bundle_dir / "package.json") or {}
    version = str(pkg.get("version") or "unknown") if isinstance(pkg, dict) else "unknown"

    agents = check_agents_installed(
        claude_settings=claude_settings,
        claude_installed=claude_installed,
        codex_config=codex_config,
        codex_hooks=codex_hooks,
        gemini_extensions=gemini_extensions,
        opencode_config=opencode_config,
        antigravity_mcp=antigravity_mcp,
    )
    active_agents = [name for name, st in agents.items() if st.get("installed")]
    telemetry_off = check_provider_telemetry_off(
        claude_settings=claude_settings,
        codex_config=codex_config,
        gemini_settings=gemini_settings,
    )
    stats = read_context_mode_stats(data_dir=data_dir)

    return {
        "ok": True,
        "defaultEnabled": True,
        "enabled": enabled,
        "installed": server_ok and hook_ok,
        "cliAvailable": cli_bin.is_file() and os.access(cli_bin, os.X_OK),
        "bundlePath": str(bundle_dir),
        "cliPath": str(cli_bin),
        "version": version,
        "license": "Elastic-2.0",
        "zeroTelemetryVerified": all(telemetry_off.values()),
        "providerTelemetryOff": telemetry_off,
        "agents": agents,
        "activeAgents": active_agents,
        "activeAgentCount": len(active_agents),
        "totalAgents": len(agents),
        "stats": stats,
    }
