"""Primary Herdr read-only terminal multiplexer adapter.

Uses documented read-only Herdr CLI commands (`herdr api snapshot`,
`herdr pane read <pane_id> --source visible --format ansi`) to discover live
workspaces, tabs, panes, and agents, bind exact session IDs strictly without
promoting fuzzy title matches, detect pane restarts/disappearances via
generation tokens, and support validated external focus or attach commands.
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

HERDR_PANE_ID_RE = re.compile(r"^[A-Za-z0-9:_-]{1,64}$")
_SPINNER_PREFIX_RE = re.compile(
    r"^[\u25d0-\u25d3\u2800-\u28ff\u2733\u273b\u2722\u25cf\u25cb\u25cc\u25ef\u2022\u2299\u27f3\u21bb*]+\s*"
)


def resolve_herdr_binary(override: str | None = None) -> str | None:
    if override:
        return override if Path(override).exists() else None
    found = shutil.which("herdr")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "herdr",
        Path("/opt/homebrew/bin/herdr"),
        Path("/usr/local/bin/herdr"),
    ):
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _clean_title(stripped: Any, raw: Any) -> str:
    if isinstance(stripped, str) and stripped.strip():
        return stripped.strip()
    if isinstance(raw, str) and raw.strip():
        return _SPINNER_PREFIX_RE.sub("", raw.strip()).strip()
    return ""


def _parse_herdr_snapshot_json(raw_stdout: str) -> dict[str, Any] | None:
    if not raw_stdout or not raw_stdout.strip():
        return None
    try:
        doc = json.loads(raw_stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(doc, dict):
        return None
    result = doc.get("result") if isinstance(doc.get("result"), dict) else doc
    snapshot = result.get("snapshot") if isinstance(result.get("snapshot"), dict) else None
    return snapshot


def _extract_layout_dims(snapshot: dict[str, Any]) -> dict[str, tuple[int | None, int | None]]:
    dims: dict[str, tuple[int | None, int | None]] = {}
    layouts = snapshot.get("layouts")
    if not isinstance(layouts, list):
        return dims
    for layout in layouts:
        if not isinstance(layout, dict):
            continue
        panes = layout.get("panes")
        if not isinstance(panes, list):
            continue
        for entry in panes:
            if not isinstance(entry, dict):
                continue
            pid = entry.get("pane_id")
            rect = entry.get("rect")
            if isinstance(pid, str) and isinstance(rect, dict):
                rows = rect.get("height") if isinstance(rect.get("height"), int) else None
                cols = rect.get("width") if isinstance(rect.get("width"), int) else None
                dims[pid] = (rows, cols)
    return dims


def parse_herdr_panes(snapshot: dict[str, Any]) -> list[TerminalPaneInfo]:
    """Convert a Herdr `api snapshot` object into normalized TerminalPaneInfo rows."""
    focused_pane_id = (
        snapshot.get("focused_pane_id")
        if isinstance(snapshot.get("focused_pane_id"), str)
        else None
    )
    layout_dims = _extract_layout_dims(snapshot)

    # Merge `panes` and `agents` keyed by pane_id (preserving order, preferring richer fields)
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for list_key in ("panes", "agents"):
        entries = snapshot.get(list_key)
        if not isinstance(entries, list):
            continue
        for item in entries:
            if not isinstance(item, dict):
                continue
            pid = item.get("pane_id")
            if not isinstance(pid, str) or not pid.strip():
                continue
            pid = pid.strip()
            if pid not in merged:
                merged[pid] = dict(item)
                order.append(pid)
            else:
                for k, v in item.items():
                    if v is not None and (k not in merged[pid] or merged[pid][k] is None):
                        merged[pid][k] = v

    panes: list[TerminalPaneInfo] = []
    for pid in order:
        item = merged[pid]
        fg_cwd = item.get("foreground_cwd")
        base_cwd = item.get("cwd")
        cwd = (
            fg_cwd.strip()
            if isinstance(fg_cwd, str) and fg_cwd.strip()
            else (base_cwd.strip() if isinstance(base_cwd, str) else "")
        )
        title = _clean_title(item.get("terminal_title_stripped"), item.get("terminal_title"))
        agent_raw = item.get("agent")
        agent = agent_raw.strip().lower() if isinstance(agent_raw, str) and agent_raw.strip() else None
        status_raw = item.get("agent_status")
        agent_state = (
            status_raw.strip().lower()
            if isinstance(status_raw, str) and status_raw.strip()
            else None
        )

        # Strict session binding policy (tfInsightsHardenedFinal.md Section 5):
        # ONLY an explicit provider session ID from Herdr earns "exact_session".
        provider_session_id: str | None = None
        session_source: str | None = None
        binding_confidence = "unbound"
        agent_session = item.get("agent_session")
        if isinstance(agent_session, dict):
            sess_kind = agent_session.get("kind")
            sess_val = agent_session.get("value")
            sess_src = agent_session.get("source")
            if sess_kind == "id" and isinstance(sess_val, str) and sess_val.strip():
                provider_session_id = sess_val.strip()
                session_source = sess_src.strip() if isinstance(sess_src, str) and sess_src.strip() else "herdr"
                binding_confidence = "exact_session"
        if binding_confidence != "exact_session" and (agent or title or cwd):
            binding_confidence = "discovery_only"

        terminal_id = item.get("terminal_id") if isinstance(item.get("terminal_id"), str) else ""
        revision = item.get("revision") if isinstance(item.get("revision"), int) else 0
        pane_generation = (
            f"{terminal_id}:r{revision}" if terminal_id else f"rev:{revision}"
        )

        rows, cols = layout_dims.get(pid, (None, None))
        scroll = item.get("scroll")
        if rows is None and isinstance(scroll, dict) and isinstance(scroll.get("viewport_rows"), int):
            rows = scroll["viewport_rows"]

        focused = bool(item.get("focused") is True or (focused_pane_id and pid == focused_pane_id))
        attach_cmd = (
            f"herdr agent attach {shlex.quote(pid)}"
            if agent
            else "herdr"
        )

        panes.append(
            TerminalPaneInfo(
                adapter="herdr",
                pane_id=pid,
                title=title or (f"{agent} ({pid})" if agent else pid),
                cwd=cwd,
                workspace_id=item.get("workspace_id") if isinstance(item.get("workspace_id"), str) else None,
                tab_id=item.get("tab_id") if isinstance(item.get("tab_id"), str) else None,
                agent=agent,
                agent_state=agent_state,
                focused=focused,
                pane_generation=pane_generation,
                binding_confidence=binding_confidence,
                provider_session_id=provider_session_id,
                session_source=session_source,
                attach_command=attach_cmd,
                popout_supported=True,
                rows=rows,
                cols=cols,
            )
        )

    return panes


class HerdrAdapter(TerminalMuxAdapter):
    """Primary observational Herdr adapter with strict pane-generation tracking."""

    adapter_id = "herdr"
    adapter_name = "Herdr"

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
        # Tracks last observed (terminal_id_prefix, frame_hash, changed_at_monotonic) per pane_id
        self._observed_state: dict[str, tuple[str, str, float]] = {}

    def _binary(self) -> str | None:
        if self._binary_override:
            return self._binary_override
        return resolve_herdr_binary()

    def _fetch_snapshot(self, binary: str) -> dict[str, Any] | None:
        rc, stdout, _ = self._run([binary, "api", "snapshot"], self._timeout_s)
        if rc != 0:
            return None
        return _parse_herdr_snapshot_json(stdout)

    def probe_capabilities(self) -> AdapterCapabilities:
        binary = self._binary()
        if not binary:
            return AdapterCapabilities(
                id=self.adapter_id,
                name=self.adapter_name,
                installed=False,
                status="not_installed",
                unsupported_notes=[
                    "Herdr binary not found on PATH or in ~/.local/bin/herdr.",
                ],
            )

        rc_ver, out_ver, _ = self._run([binary, "--version"], self._timeout_s)
        version = out_ver.strip().splitlines()[0].strip() if rc_ver == 0 and out_ver.strip() else None

        snapshot = self._fetch_snapshot(binary)
        notes = [
            "Phase 2 observation mode is strictly read-only; automated typing and resize leases remain disabled.",
        ]
        if snapshot is None:
            notes.insert(0, "Herdr server is not running; start Herdr in a terminal to observe live panes.")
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
            can_focus_external=True,
            can_pop_out=True,
            can_attach_interactive=False,
            unsupported_notes=notes,
        )

    def discover_panes(self) -> list[TerminalPaneInfo]:
        binary = self._binary()
        if not binary:
            return []
        snapshot = self._fetch_snapshot(binary)
        if snapshot is None:
            return []
        return parse_herdr_panes(snapshot)

    @staticmethod
    def _terminal_identity(pane_generation: str) -> str:
        # Terminal ID stays stable across minor revisions; changes when a pane restarts/recreates.
        if ":r" in pane_generation:
            return pane_generation.split(":r", 1)[0]
        return pane_generation

    def observe_frame(
        self,
        pane_id: str,
        *,
        camera_safe: bool = False,
        expected_generation: str | None = None,
    ) -> TerminalFrame:
        observed_at = utc_now_iso()
        if not pane_id or not HERDR_PANE_ID_RE.fullmatch(pane_id):
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                stale=True,
                observed_at_utc=observed_at,
                error="Invalid Herdr paneId format.",
            )

        binary = self._binary()
        if not binary:
            return TerminalFrame(
                ok=False,
                adapter=self.adapter_id,
                pane_id=pane_id,
                stale=True,
                observed_at_utc=observed_at,
                error="Herdr binary is not installed.",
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
                popout_supported=False,
                error=f"Herdr pane '{pane_id}' is no longer present (closed or server restarted).",
            )

        # Detect pane restart/replacement via expected_generation or prior terminal_id
        current_term_id = self._terminal_identity(pane.pane_generation)
        if expected_generation:
            expected_term_id = self._terminal_identity(expected_generation)
            if expected_term_id and current_term_id and expected_term_id != current_term_id:
                return TerminalFrame(
                    ok=False,
                    adapter=self.adapter_id,
                    pane_id=pane_id,
                    title=mask_camera_safe_text(pane.title) if camera_safe else pane.title,
                    cwd=mask_camera_safe_text(pane.cwd) if camera_safe else pane.cwd,
                    stale=True,
                    pane_generation=pane.pane_generation,
                    binding_confidence="discovery_only",
                    provider_session_id=None,
                    agent=pane.agent,
                    agent_state=pane.agent_state,
                    observed_at_utc=observed_at,
                    popout_supported=True,
                    attach_command=pane.attach_command,
                    error=(
                        f"Herdr pane '{pane_id}' restarted (generation changed from "
                        f"{expected_generation} to {pane.pane_generation}); re-select pane to rebind."
                    ),
                )

        # Read visible ANSI frame strictly read-only
        rc, stdout, stderr = self._run(
            [binary, "pane", "read", pane_id, "--source", "visible", "--format", "ansi"],
            self._timeout_s,
        )
        if rc != 0 or not stdout:
            rc2, stdout2, stderr2 = self._run(
                [binary, "pane", "read", pane_id, "--source", "recent", "--format", "ansi", "--lines", "120"],
                self._timeout_s,
            )
            if rc2 == 0 and stdout2:
                rc, stdout, stderr = rc2, stdout2, stderr2
            elif rc != 0:
                return TerminalFrame(
                    ok=False,
                    adapter=self.adapter_id,
                    pane_id=pane_id,
                    title=mask_camera_safe_text(pane.title) if camera_safe else pane.title,
                    cwd=mask_camera_safe_text(pane.cwd) if camera_safe else pane.cwd,
                    stale=True,
                    pane_generation=pane.pane_generation,
                    binding_confidence=pane.binding_confidence,
                    provider_session_id=pane.provider_session_id,
                    agent=pane.agent,
                    agent_state=pane.agent_state,
                    observed_at_utc=observed_at,
                    popout_supported=True,
                    attach_command=pane.attach_command,
                    error=(stderr or stderr2 or "Failed to read Herdr pane frame.").strip(),
                )

        sanitized = sanitize_terminal_frame(stdout, camera_safe=camera_safe)
        now_mono = time.monotonic()
        with self._lock:
            prev = self._observed_state.get(pane_id)
            explicit_rebind = bool(
                expected_generation
                and self._terminal_identity(expected_generation) == current_term_id
            )
            if prev is not None:
                prev_term_id, prev_hash, prev_changed = prev
                if (
                    not explicit_rebind
                    and prev_term_id
                    and current_term_id
                    and prev_term_id != current_term_id
                ):
                    # Pane silently restarted between observations without explicit rebind
                    self._observed_state[pane_id] = (current_term_id, sanitized["frameHash"], now_mono)
                    return TerminalFrame(
                        ok=False,
                        adapter=self.adapter_id,
                        pane_id=pane_id,
                        title=mask_camera_safe_text(pane.title) if camera_safe else pane.title,
                        cwd=mask_camera_safe_text(pane.cwd) if camera_safe else pane.cwd,
                        stale=True,
                        pane_generation=pane.pane_generation,
                        binding_confidence="discovery_only",
                        provider_session_id=None,
                        agent=pane.agent,
                        agent_state=pane.agent_state,
                        observed_at_utc=observed_at,
                        popout_supported=True,
                        attach_command=pane.attach_command,
                        error=(
                            f"Herdr pane '{pane_id}' restarted (terminal identity changed from "
                            f"{prev_term_id} to {current_term_id}); rebind required."
                        ),
                    )
                if prev_term_id == current_term_id and prev_hash == sanitized["frameHash"]:
                    frame_age_ms = max(0, int((now_mono - prev_changed) * 1000))
                else:
                    frame_age_ms = 0
                    self._observed_state[pane_id] = (current_term_id, sanitized["frameHash"], now_mono)
            else:
                frame_age_ms = 0
                self._observed_state[pane_id] = (current_term_id, sanitized["frameHash"], now_mono)

        title = mask_camera_safe_text(pane.title) if camera_safe else pane.title
        cwd = mask_camera_safe_text(pane.cwd) if camera_safe else pane.cwd
        attach_cmd = (
            mask_camera_safe_text(pane.attach_command)
            if (camera_safe and pane.attach_command)
            else pane.attach_command
        )

        return TerminalFrame(
            ok=True,
            adapter=self.adapter_id,
            pane_id=pane_id,
            title=title,
            cwd=cwd,
            mode="observe_only",
            stale=False,
            pane_generation=pane.pane_generation,
            binding_confidence=pane.binding_confidence,
            provider_session_id=pane.provider_session_id,
            agent=pane.agent,
            agent_state=pane.agent_state,
            frame_age_ms=frame_age_ms,
            observed_at_utc=observed_at,
            frame_hash=sanitized["frameHash"],
            ansi_text=sanitized["ansiText"],
            plain_text=sanitized["plainText"],
            lines=sanitized["lines"],
            stripped_controls=sanitized["strippedControls"],
            popout_supported=True,
            attach_command=attach_cmd,
        )

    def popout_pane(
        self,
        pane_id: str,
        discovered_panes: list[TerminalPaneInfo],
    ) -> dict[str, Any]:
        if not pane_id or not HERDR_PANE_ID_RE.fullmatch(pane_id):
            return {"ok": False, "error": "Invalid Herdr paneId."}
        pane = next((p for p in discovered_panes if p.pane_id == pane_id), None)
        if pane is None:
            return {
                "ok": False,
                "error": f"Herdr pane '{pane_id}' was not found among live discovered panes.",
            }

        binary = self._binary()
        attach_cmd = pane.attach_command or (
            f"herdr agent attach {shlex.quote(pane_id)}" if pane.agent else "herdr"
        )
        if binary and pane.agent:
            rc, _, stderr = self._run([binary, "agent", "focus", pane_id], self._timeout_s)
            if rc == 0:
                return {
                    "ok": True,
                    "mode": "focused_external",
                    "adapter": self.adapter_id,
                    "paneId": pane_id,
                    "command": attach_cmd,
                }
            return {
                "ok": True,
                "mode": "attach_command",
                "adapter": self.adapter_id,
                "paneId": pane_id,
                "command": attach_cmd,
                "note": (stderr.strip() or "External focus unavailable; use attach command."),
            }

        return {
            "ok": True,
            "mode": "attach_command",
            "adapter": self.adapter_id,
            "paneId": pane_id,
            "command": attach_cmd,
        }
