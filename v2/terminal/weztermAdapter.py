"""Modular Bring-Your-Own-Terminal adapters for WezTerm, tmux, and Zellij.

All discovery and frame capture paths are strictly read-only and never use a
shell. External pop-out validates target identifiers against currently
discovered live panes/sessions only.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .adapters import (
    AdapterCapabilities,
    TerminalFrame,
    TerminalMuxAdapter,
    TerminalPaneInfo,
    mask_camera_safe_text,
    run_readonly_cmd,
    sanitize_terminal_frame,
    utc_now_iso,
)

CmdRunner = Callable[[list[str], float], tuple[int, str, str]]

WEZTERM_PANE_ID_RE = re.compile(r"^[0-9]{1,10}$")
TMUX_PANE_ID_RE = re.compile(r"^%[0-9]{1,10}$")
ZELLIJ_SESSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_ANSI_STRIP_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _resolve_binary(name: str, extra_paths: tuple[str, ...], override: str | None = None) -> str | None:
    if override:
        return override if Path(override).exists() else None
    found = shutil.which(name)
    if found:
        return found
    for raw_path in extra_paths:
        p = Path(raw_path)
        if p.exists() and os.access(p, os.X_OK):
            return str(p)
    return None


def _clean_file_uri(raw_cwd: Any) -> str:
    if not isinstance(raw_cwd, str) or not raw_cwd.strip():
        return ""
    text = raw_cwd.strip()
    if text.startswith("file://"):
        parsed = urlparse(text)
        path_part = unquote(parsed.path)
        if path_part.endswith("/") and len(path_part) > 1:
            path_part = path_part.rstrip("/")
        return path_part
    return text


# ---------------------------------------------------------------------------
# WezTerm Adapter
# ---------------------------------------------------------------------------


class WezTermAdapter(TerminalMuxAdapter):
    """Modular WezTerm CLI adapter supporting discovery, ANSI snapshot, and focus."""

    adapter_id = "wezterm"
    adapter_name = "WezTerm"

    def __init__(
        self,
        *,
        binary_override: str | None = None,
        cmd_runner: CmdRunner = run_readonly_cmd,
        timeout_s: float = 2.0,
    ) -> None:
        self._binary_override = binary_override
        self._run = cmd_runner
        self._timeout_s = timeout_s
        self._lock = threading.Lock()
        self._observed_state: dict[str, tuple[str, str, float]] = {}

    def _binary(self) -> str | None:
        if self._binary_override:
            return self._binary_override
        return _resolve_binary(
            "wezterm",
            (
                "/opt/homebrew/bin/wezterm",
                "/usr/local/bin/wezterm",
                "/Applications/WezTerm.app/Contents/MacOS/wezterm",
            ),
        )

    def _list_raw(self, binary: str) -> list[dict[str, Any]] | None:
        rc, stdout, _ = self._run([binary, "cli", "list", "--format", "json"], self._timeout_s)
        if rc != 0 or not stdout.strip():
            return None
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, list):
            return None
        return [item for item in parsed if isinstance(item, dict)]

    def probe_capabilities(self) -> AdapterCapabilities:
        binary = self._binary()
        if not binary:
            return AdapterCapabilities(
                id=self.adapter_id,
                name=self.adapter_name,
                installed=False,
                status="not_installed",
                unsupported_notes=[
                    "WezTerm binary not found in /opt/homebrew/bin/wezterm or PATH.",
                ],
            )

        rc_ver, out_ver, _ = self._run([binary, "--version"], self._timeout_s)
        version = out_ver.strip().splitlines()[0].strip() if rc_ver == 0 and out_ver.strip() else None

        raw_panes = self._list_raw(binary)
        notes = [
            "WezTerm provides point-in-time ANSI pane snapshots and external window/pane focus; native WezTerm GUI stays in its own window.",
        ]
        if raw_panes is None:
            notes.insert(0, "No active WezTerm mux socket detected; open WezTerm to discover live panes.")
            return AdapterCapabilities(
                id=self.adapter_id,
                name=self.adapter_name,
                installed=True,
                binary_path=binary,
                version=version,
                status="available_no_server",
                can_discover=False,
                can_observe_frame=False,
                can_stream=False,
                can_focus_external=False,
                can_pop_out=False,
                can_attach_interactive=False,
                unsupported_notes=notes,
            )

        return AdapterCapabilities(
            id=self.adapter_id,
            name=self.adapter_name,
            installed=True,
            binary_path=binary,
            version=version,
            status="ready",
            can_discover=True,
            can_observe_frame=True,
            can_stream=True,
            can_focus_external=True,
            can_pop_out=True,
            can_attach_interactive=False,
            unsupported_notes=notes,
        )

    def discover_panes(self) -> list[TerminalPaneInfo]:
        binary = self._binary()
        if not binary:
            return []
        raw_panes = self._list_raw(binary)
        if not raw_panes:
            return []

        panes: list[TerminalPaneInfo] = []
        for item in raw_panes:
            raw_pid = item.get("pane_id")
            if isinstance(raw_pid, bool) or not isinstance(raw_pid, int) or raw_pid < 0:
                continue
            pid_str = str(raw_pid)
            win_id = item.get("window_id")
            tab_id = item.get("tab_id")
            tty_name = item.get("tty_name") if isinstance(item.get("tty_name"), str) else ""
            size = item.get("size") if isinstance(item.get("size"), dict) else {}
            rows = size.get("rows") if isinstance(size.get("rows"), int) else None
            cols = size.get("cols") if isinstance(size.get("cols"), int) else None
            title = (
                item.get("title").strip()
                if isinstance(item.get("title"), str) and item.get("title").strip()
                else f"pane {pid_str}"
            )
            cwd = _clean_file_uri(item.get("cwd"))
            generation = f"win{win_id}:tab{tab_id}:tty:{tty_name}"

            panes.append(
                TerminalPaneInfo(
                    adapter=self.adapter_id,
                    pane_id=pid_str,
                    title=title,
                    cwd=cwd,
                    workspace_id=item.get("workspace") if isinstance(item.get("workspace"), str) else None,
                    tab_id=str(tab_id) if isinstance(tab_id, int) else None,
                    window_id=str(win_id) if isinstance(win_id, int) else None,
                    focused=bool(item.get("is_active") is True),
                    pane_generation=generation,
                    binding_confidence="discovery_only",
                    provider_session_id=None,
                    attach_command=f"wezterm cli activate-pane --pane-id {pid_str}",
                    popout_supported=True,
                    rows=rows,
                    cols=cols,
                )
            )
        return panes

    def observe_frame(
        self,
        pane_id: str,
        *,
        camera_safe: bool = False,
        expected_generation: str | None = None,
    ) -> TerminalFrame:
        observed_at = utc_now_iso()
        if not pane_id or not WEZTERM_PANE_ID_RE.fullmatch(pane_id):
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                stale=True,
                observed_at_utc=observed_at,
                error="Invalid WezTerm paneId: must be a non-negative integer.",
            )

        binary = self._binary()
        if not binary:
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                stale=True,
                observed_at_utc=observed_at,
                error="WezTerm binary is not installed.",
            )

        panes = self.discover_panes()
        pane = next((p for p in panes if p.pane_id == pane_id), None)
        if pane is None:
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                stale=True,
                observed_at_utc=observed_at,
                error=f"WezTerm pane '{pane_id}' is no longer present.",
            )

        if expected_generation and pane.pane_generation and expected_generation != pane.pane_generation:
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                title=mask_camera_safe_text(pane.title) if camera_safe else pane.title,
                cwd=mask_camera_safe_text(pane.cwd) if camera_safe else pane.cwd,
                stale=True,
                pane_generation=pane.pane_generation,
                binding_confidence="discovery_only",
                observed_at_utc=observed_at,
                popout_supported=True,
                attach_command=pane.attach_command,
                error=(
                    f"WezTerm pane '{pane_id}' changed generation from "
                    f"{expected_generation} to {pane.pane_generation}; rebind required."
                ),
            )

        rc, stdout, stderr = self._run(
            [binary, "cli", "get-text", "--pane-id", pane_id, "--escapes"],
            self._timeout_s,
        )
        if rc != 0:
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                title=mask_camera_safe_text(pane.title) if camera_safe else pane.title,
                cwd=mask_camera_safe_text(pane.cwd) if camera_safe else pane.cwd,
                stale=True,
                pane_generation=pane.pane_generation,
                binding_confidence="discovery_only",
                observed_at_utc=observed_at,
                popout_supported=True,
                attach_command=pane.attach_command,
                error=(stderr.strip() or "Failed to read WezTerm pane text."),
            )

        sanitized = sanitize_terminal_frame(stdout, camera_safe=camera_safe)
        now_mono = time.monotonic()
        with self._lock:
            prev = self._observed_state.get(pane_id)
            if prev is not None:
                prev_gen, prev_hash, prev_changed = prev
                if prev_gen and pane.pane_generation and prev_gen != pane.pane_generation:
                    self._observed_state[pane_id] = (pane.pane_generation, sanitized["frameHash"], now_mono)
                    return TerminalFrame(
                        ok=False,
                        adapter=self.adapter_id,
                        pane_id=pane_id,
                        title=mask_camera_safe_text(pane.title) if camera_safe else pane.title,
                        cwd=mask_camera_safe_text(pane.cwd) if camera_safe else pane.cwd,
                        stale=True,
                        pane_generation=pane.pane_generation,
                        binding_confidence="discovery_only",
                        observed_at_utc=observed_at,
                        popout_supported=True,
                        attach_command=pane.attach_command,
                        error=f"WezTerm pane '{pane_id}' restarted; re-select pane to rebind.",
                    )
                if prev_hash == sanitized["frameHash"]:
                    frame_age_ms = max(0, int((now_mono - prev_changed) * 1000))
                else:
                    frame_age_ms = 0
                    self._observed_state[pane_id] = (pane.pane_generation, sanitized["frameHash"], now_mono)
            else:
                frame_age_ms = 0
                self._observed_state[pane_id] = (pane.pane_generation, sanitized["frameHash"], now_mono)

        return TerminalFrame(
            ok=True,
            adapter=self.adapter_id,
            pane_id=pane_id,
            title=mask_camera_safe_text(pane.title) if camera_safe else pane.title,
            cwd=mask_camera_safe_text(pane.cwd) if camera_safe else pane.cwd,
            mode="observe_only",
            stale=False,
            pane_generation=pane.pane_generation,
            binding_confidence="discovery_only",
            provider_session_id=None,
            frame_age_ms=frame_age_ms,
            observed_at_utc=observed_at,
            frame_hash=sanitized["frameHash"],
            ansi_text=sanitized["ansiText"],
            plain_text=sanitized["plainText"],
            lines=sanitized["lines"],
            stripped_controls=sanitized["strippedControls"],
            popout_supported=True,
            attach_command=pane.attach_command,
        )

    def popout_pane(
        self,
        pane_id: str,
        discovered_panes: list[TerminalPaneInfo],
    ) -> dict[str, Any]:
        # Strict integer validation: reject anything that is not digits only.
        if not pane_id or not WEZTERM_PANE_ID_RE.fullmatch(pane_id):
            return {
                "ok": False,
                "error": "Invalid WezTerm paneId: must be a strict integer.",
            }
        pane = next((p for p in discovered_panes if p.pane_id == pane_id), None)
        if pane is None:
            return {
                "ok": False,
                "error": f"WezTerm pane '{pane_id}' is not among currently discovered live panes.",
            }
        binary = self._binary()
        if not binary:
            return {"ok": False, "error": "WezTerm binary is not installed."}

        pane_int = int(pane_id)
        rc, _, stderr = self._run(
            [binary, "cli", "activate-pane", "--pane-id", str(pane_int)],
            self._timeout_s,
        )
        if rc != 0:
            return {
                "ok": False,
                "error": stderr.strip() or f"Failed to focus WezTerm pane {pane_int}.",
            }
        return {
            "ok": True,
            "mode": "focused_external",
            "adapter": self.adapter_id,
            "paneId": str(pane_int),
            "command": f"wezterm cli activate-pane --pane-id {pane_int}",
        }


# ---------------------------------------------------------------------------
# tmux Adapter
# ---------------------------------------------------------------------------


_TMUX_FORMAT = (
    "#{session_name}\t#{window_index}\t#{pane_id}\t#{pane_title}\t"
    "#{pane_current_path}\t#{pane_active}\t#{pane_pid}\t#{pane_width}\t#{pane_height}"
)


class TmuxAdapter(TerminalMuxAdapter):
    """Modular tmux adapter for pane listing, capture-pane snapshots, and attach commands."""

    adapter_id = "tmux"
    adapter_name = "tmux"

    def __init__(
        self,
        *,
        binary_override: str | None = None,
        cmd_runner: CmdRunner = run_readonly_cmd,
        timeout_s: float = 2.0,
    ) -> None:
        self._binary_override = binary_override
        self._run = cmd_runner
        self._timeout_s = timeout_s
        self._lock = threading.Lock()
        self._observed_state: dict[str, tuple[str, str, float]] = {}

    def _binary(self) -> str | None:
        if self._binary_override:
            return self._binary_override
        return _resolve_binary("tmux", ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux"))

    def probe_capabilities(self) -> AdapterCapabilities:
        binary = self._binary()
        if not binary:
            return AdapterCapabilities(
                id=self.adapter_id,
                name=self.adapter_name,
                installed=False,
                status="not_installed",
                unsupported_notes=["tmux binary not found on PATH."],
            )

        rc_ver, out_ver, _ = self._run([binary, "-V"], self._timeout_s)
        version = out_ver.strip().splitlines()[0].strip() if rc_ver == 0 and out_ver.strip() else None

        rc_ls, _, _ = self._run([binary, "list-panes", "-a", "-F", "#{pane_id}"], self._timeout_s)
        notes = [
            "External focus uses a copyable `tmux attach-session` command rather than mutating terminal focus directly.",
        ]
        if rc_ls != 0:
            notes.insert(0, "No running tmux server found; start a tmux session to observe panes.")
            return AdapterCapabilities(
                id=self.adapter_id,
                name=self.adapter_name,
                installed=True,
                binary_path=binary,
                version=version,
                status="available_no_server",
                can_discover=False,
                can_observe_frame=False,
                can_stream=False,
                can_focus_external=False,
                can_pop_out=True,
                can_attach_interactive=False,
                unsupported_notes=notes,
            )

        return AdapterCapabilities(
            id=self.adapter_id,
            name=self.adapter_name,
            installed=True,
            binary_path=binary,
            version=version,
            status="ready",
            can_discover=True,
            can_observe_frame=True,
            can_stream=True,
            can_focus_external=False,
            can_pop_out=True,
            can_attach_interactive=False,
            unsupported_notes=notes,
        )

    def discover_panes(self) -> list[TerminalPaneInfo]:
        binary = self._binary()
        if not binary:
            return []
        rc, stdout, _ = self._run([binary, "list-panes", "-a", "-F", _TMUX_FORMAT], self._timeout_s)
        if rc != 0 or not stdout.strip():
            return []

        panes: list[TerminalPaneInfo] = []
        for raw_line in stdout.splitlines():
            parts = raw_line.split("\t")
            if len(parts) < 9:
                continue
            session_name, win_idx, pane_id, title, cwd, active, pid, width, height = parts[:9]
            pane_id = pane_id.strip()
            if not TMUX_PANE_ID_RE.fullmatch(pane_id):
                continue
            session_name = session_name.strip()
            attach_cmd = f"tmux attach-session -t {shlex.quote(session_name)}" if session_name else "tmux attach"
            rows = int(height) if height.strip().isdigit() else None
            cols = int(width) if width.strip().isdigit() else None
            generation = f"{session_name}:{win_idx}:pid:{pid.strip()}"

            panes.append(
                TerminalPaneInfo(
                    adapter=self.adapter_id,
                    pane_id=pane_id,
                    title=title.strip() or f"{session_name}:{win_idx}",
                    cwd=cwd.strip(),
                    workspace_id=session_name or None,
                    tab_id=win_idx.strip() or None,
                    focused=(active.strip() == "1"),
                    pane_generation=generation,
                    binding_confidence="discovery_only",
                    provider_session_id=None,
                    attach_command=attach_cmd,
                    popout_supported=True,
                    rows=rows,
                    cols=cols,
                    session_name=session_name or None,
                )
            )
        return panes

    def observe_frame(
        self,
        pane_id: str,
        *,
        camera_safe: bool = False,
        expected_generation: str | None = None,
    ) -> TerminalFrame:
        observed_at = utc_now_iso()
        if not pane_id or not TMUX_PANE_ID_RE.fullmatch(pane_id):
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                stale=True,
                observed_at_utc=observed_at,
                error="Invalid tmux paneId: must match %<digits>.",
            )

        binary = self._binary()
        if not binary:
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                stale=True,
                observed_at_utc=observed_at,
                error="tmux binary is not installed.",
            )

        panes = self.discover_panes()
        pane = next((p for p in panes if p.pane_id == pane_id), None)
        if pane is None:
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                stale=True,
                observed_at_utc=observed_at,
                error=f"tmux pane '{pane_id}' is no longer present.",
            )

        if expected_generation and pane.pane_generation and expected_generation != pane.pane_generation:
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                title=mask_camera_safe_text(pane.title) if camera_safe else pane.title,
                cwd=mask_camera_safe_text(pane.cwd) if camera_safe else pane.cwd,
                stale=True,
                pane_generation=pane.pane_generation,
                binding_confidence="discovery_only",
                observed_at_utc=observed_at,
                popout_supported=True,
                attach_command=pane.attach_command,
                error=f"tmux pane '{pane_id}' restarted; rebind required.",
            )

        rc, stdout, stderr = self._run(
            [binary, "capture-pane", "-p", "-e", "-t", pane_id],
            self._timeout_s,
        )
        if rc != 0:
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                title=mask_camera_safe_text(pane.title) if camera_safe else pane.title,
                cwd=mask_camera_safe_text(pane.cwd) if camera_safe else pane.cwd,
                stale=True,
                pane_generation=pane.pane_generation,
                binding_confidence="discovery_only",
                observed_at_utc=observed_at,
                popout_supported=True,
                attach_command=pane.attach_command,
                error=stderr.strip() or "Failed to capture tmux pane.",
            )

        sanitized = sanitize_terminal_frame(stdout, camera_safe=camera_safe)
        now_mono = time.monotonic()
        with self._lock:
            prev = self._observed_state.get(pane_id)
            if prev is not None and prev[0] == pane.pane_generation and prev[1] == sanitized["frameHash"]:
                frame_age_ms = max(0, int((now_mono - prev[2]) * 1000))
            else:
                frame_age_ms = 0
                self._observed_state[pane_id] = (pane.pane_generation, sanitized["frameHash"], now_mono)

        return TerminalFrame(
            ok=True,
            adapter=self.adapter_id,
            pane_id=pane_id,
            title=mask_camera_safe_text(pane.title) if camera_safe else pane.title,
            cwd=mask_camera_safe_text(pane.cwd) if camera_safe else pane.cwd,
            mode="observe_only",
            stale=False,
            pane_generation=pane.pane_generation,
            binding_confidence="discovery_only",
            provider_session_id=None,
            frame_age_ms=frame_age_ms,
            observed_at_utc=observed_at,
            frame_hash=sanitized["frameHash"],
            ansi_text=sanitized["ansiText"],
            plain_text=sanitized["plainText"],
            lines=sanitized["lines"],
            stripped_controls=sanitized["strippedControls"],
            popout_supported=True,
            attach_command=pane.attach_command,
        )

    def popout_pane(
        self,
        pane_id: str,
        discovered_panes: list[TerminalPaneInfo],
    ) -> dict[str, Any]:
        if not pane_id or not TMUX_PANE_ID_RE.fullmatch(pane_id):
            return {"ok": False, "error": "Invalid tmux paneId: must match %<digits>."}
        pane = next((p for p in discovered_panes if p.pane_id == pane_id), None)
        if pane is None:
            return {
                "ok": False,
                "error": f"tmux pane '{pane_id}' was not found among live panes.",
            }
        session_name = pane.session_name or pane.workspace_id or ""
        command = (
            f"tmux attach-session -t {shlex.quote(session_name)}"
            if session_name
            else "tmux attach-session"
        )
        return {
            "ok": True,
            "mode": "attach_command",
            "adapter": self.adapter_id,
            "paneId": pane_id,
            "command": command,
        }


# ---------------------------------------------------------------------------
# Zellij Adapter
# ---------------------------------------------------------------------------


class ZellijAdapter(TerminalMuxAdapter):
    """Modular Zellij adapter with honest bounded CLI capabilities."""

    adapter_id = "zellij"
    adapter_name = "Zellij"

    def __init__(
        self,
        *,
        binary_override: str | None = None,
        cmd_runner: CmdRunner = run_readonly_cmd,
        timeout_s: float = 2.0,
    ) -> None:
        self._binary_override = binary_override
        self._run = cmd_runner
        self._timeout_s = timeout_s

    def _binary(self) -> str | None:
        if self._binary_override:
            return self._binary_override
        return _resolve_binary("zellij", ("/opt/homebrew/bin/zellij", "/usr/local/bin/zellij"))

    def _list_sessions_raw(self, binary: str) -> tuple[bool, list[tuple[str, bool, str]]]:
        rc, stdout, _ = self._run([binary, "list-sessions", "--no-formatting"], self._timeout_s)
        if rc != 0:
            # Older Zellij versions may not support --no-formatting; retry cleanly
            rc, stdout, _ = self._run([binary, "list-sessions"], self._timeout_s)
            if rc != 0:
                return False, []
        sessions: list[tuple[str, bool, str]] = []
        for raw_line in stdout.splitlines():
            clean = _ANSI_STRIP_RE.sub("", raw_line).strip()
            if not clean:
                continue
            parts = clean.split(None, 1)
            name = parts[0].strip()
            if not ZELLIJ_SESSION_RE.fullmatch(name):
                continue
            rest = parts[1].strip() if len(parts) > 1 else ""
            exited = "(EXITED" in clean.upper()
            sessions.append((name, exited, rest))
        return True, sessions

    def probe_capabilities(self) -> AdapterCapabilities:
        binary = self._binary()
        if not binary:
            return AdapterCapabilities(
                id=self.adapter_id,
                name=self.adapter_name,
                installed=False,
                status="not_installed",
                unsupported_notes=["Zellij binary not found on PATH."],
            )

        rc_ver, out_ver, _ = self._run([binary, "--version"], self._timeout_s)
        version = out_ver.strip().splitlines()[0].strip() if rc_ver == 0 and out_ver.strip() else None

        ok_ls, sessions = self._list_sessions_raw(binary)
        active_sessions = [s for s in sessions if not s[1]]
        notes = [
            "Zellij CLI supports session discovery and external attach commands; per-pane frame observation without an in-session plugin is not supported.",
        ]
        if not ok_ls or not sessions:
            notes.insert(0, "No Zellij sessions detected.")
            status = "available_no_server"
        elif not active_sessions:
            notes.insert(0, f"Found {len(sessions)} exited Zellij session(s) available to resurrect via attach.")
            status = "available_no_server"
        else:
            status = "ready"

        return AdapterCapabilities(
            id=self.adapter_id,
            name=self.adapter_name,
            installed=True,
            binary_path=binary,
            version=version,
            status=status,
            can_discover=True,
            can_observe_frame=False,
            can_stream=False,
            can_focus_external=False,
            can_pop_out=True,
            can_attach_interactive=False,
            unsupported_notes=notes,
        )

    def discover_panes(self) -> list[TerminalPaneInfo]:
        binary = self._binary()
        if not binary:
            return []
        ok_ls, sessions = self._list_sessions_raw(binary)
        if not ok_ls:
            return []

        panes: list[TerminalPaneInfo] = []
        for name, exited, detail in sessions:
            state = "exited" if exited else "running"
            panes.append(
                TerminalPaneInfo(
                    adapter=self.adapter_id,
                    pane_id=name,
                    title=f"{name} ({state})" if not detail else f"{name} {detail}",
                    cwd="",
                    workspace_id=name,
                    agent_state=state,
                    focused=False,
                    pane_generation=f"zellij:{name}:{state}",
                    binding_confidence="discovery_only",
                    provider_session_id=None,
                    attach_command=f"zellij attach {shlex.quote(name)}",
                    popout_supported=True,
                    session_name=name,
                )
            )
        return panes

    def observe_frame(
        self,
        pane_id: str,
        *,
        camera_safe: bool = False,
        expected_generation: str | None = None,
    ) -> TerminalFrame:
        observed_at = utc_now_iso()
        if not pane_id or not ZELLIJ_SESSION_RE.fullmatch(pane_id):
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                stale=True,
                observed_at_utc=observed_at,
                error="Invalid Zellij session name.",
            )
        panes = self.discover_panes()
        pane = next((p for p in panes if p.pane_id == pane_id), None)
        if pane is None:
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                stale=True,
                observed_at_utc=observed_at,
                error=f"Zellij session '{pane_id}' was not found.",
            )
        return TerminalFrame(
            ok=False,
            adapter=self.adapter_id,
            pane_id=pane_id,
            title=mask_camera_safe_text(pane.title) if camera_safe else pane.title,
            cwd="",
            mode="observe_only",
            stale=False,
            pane_generation=pane.pane_generation,
            binding_confidence="discovery_only",
            provider_session_id=None,
            agent_state=pane.agent_state,
            observed_at_utc=observed_at,
            popout_supported=True,
            attach_command=pane.attach_command,
            error=(
                "Zellij does not expose per-pane frame capture over its external CLI; "
                "use the attach command to open this session in your terminal."
            ),
        )

    def popout_pane(
        self,
        pane_id: str,
        discovered_panes: list[TerminalPaneInfo],
    ) -> dict[str, Any]:
        if not pane_id or not ZELLIJ_SESSION_RE.fullmatch(pane_id):
            return {"ok": False, "error": "Invalid Zellij session name."}
        pane = next((p for p in discovered_panes if p.pane_id == pane_id), None)
        if pane is None:
            return {
                "ok": False,
                "error": f"Zellij session '{pane_id}' was not found among discovered sessions.",
            }
        return {
            "ok": True,
            "mode": "attach_command",
            "adapter": self.adapter_id,
            "paneId": pane_id,
            "command": f"zellij attach {shlex.quote(pane_id)}",
        }
