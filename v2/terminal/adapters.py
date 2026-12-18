"""Modular terminal multiplexer adapter interfaces and ANSI frame sanitizer.

Provides a clean read-only observation and validated pop-out contract across
Herdr, WezTerm, tmux, and Zellij, along with an ANSI escape sanitizer that
strips untrusted control sequences (OSC 52 clipboard, OSC 8 hyperlinks, window
titles, DCS/APC payloads) while preserving safe SGR color styling.
"""

from __future__ import annotations

import hashlib
import os
import re
import socket
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_readonly_cmd(
    argv: list[str],
    timeout_s: float = 2.0,
) -> tuple[int, str, str]:
    """Execute a bounded read-only CLI command without a shell."""
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            shell=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out after {timeout_s:.1f}s"
    except OSError as exc:
        return 126, "", str(exc)


@dataclass
class AdapterCapabilities:
    id: str
    name: str
    installed: bool
    binary_path: str | None = None
    version: str | None = None
    status: str = "not_installed"  # ready | available_no_server | not_installed | error
    can_discover: bool = False
    can_observe_frame: bool = False
    can_stream: bool = False
    can_focus_external: bool = False
    can_pop_out: bool = False
    can_attach_interactive: bool = False
    unsupported_notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "installed": self.installed,
            "binaryPath": self.binary_path,
            "version": self.version,
            "status": self.status,
            "canDiscover": self.can_discover,
            "canObserveFrame": self.can_observe_frame,
            "canStream": self.can_stream,
            "canFocusExternal": self.can_focus_external,
            "canPopOut": self.can_pop_out,
            "canAttachInteractive": self.can_attach_interactive,
            "unsupportedNotes": list(self.unsupported_notes),
        }


@dataclass
class TerminalPaneInfo:
    adapter: str
    pane_id: str
    title: str = ""
    cwd: str = ""
    workspace_id: str | None = None
    tab_id: str | None = None
    window_id: str | None = None
    agent: str | None = None
    agent_state: str | None = None
    focused: bool = False
    pane_generation: str = ""
    binding_confidence: str = "discovery_only"  # exact_session | discovery_only | unbound
    provider_session_id: str | None = None
    session_source: str | None = None
    attach_command: str | None = None
    popout_supported: bool = False
    rows: int | None = None
    cols: int | None = None
    session_name: str | None = None

    def to_dict(self, camera_safe: bool = False) -> dict[str, Any]:
        title = mask_camera_safe_text(self.title) if camera_safe else self.title
        cwd = mask_camera_safe_text(self.cwd) if camera_safe else self.cwd
        attach_cmd = (
            mask_camera_safe_text(self.attach_command)
            if (camera_safe and self.attach_command)
            else self.attach_command
        )
        return {
            "adapter": self.adapter,
            "paneId": self.pane_id,
            "title": title,
            "cwd": cwd,
            "workspaceId": self.workspace_id,
            "tabId": self.tab_id,
            "windowId": self.window_id,
            "agent": self.agent,
            "agentState": self.agent_state,
            "focused": self.focused,
            "paneGeneration": self.pane_generation,
            "bindingConfidence": self.binding_confidence,
            "providerSessionId": self.provider_session_id,
            "sessionSource": self.session_source,
            "attachCommand": attach_cmd,
            "popoutSupported": self.popout_supported,
            "rows": self.rows,
            "cols": self.cols,
            "sessionName": self.session_name,
        }


@dataclass
class TerminalFrame:
    ok: bool
    adapter: str
    pane_id: str
    title: str = ""
    cwd: str = ""
    mode: str = "observe_only"
    stale: bool = False
    pane_generation: str = ""
    binding_confidence: str = "discovery_only"
    provider_session_id: str | None = None
    agent: str | None = None
    agent_state: str | None = None
    frame_age_ms: int = 0
    observed_at_utc: str = field(default_factory=utc_now_iso)
    frame_hash: str = ""
    ansi_text: str = ""
    plain_text: str = ""
    lines: list[dict[str, Any]] = field(default_factory=list)
    stripped_controls: dict[str, int] = field(default_factory=dict)
    popout_supported: bool = False
    attach_command: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "adapter": self.adapter,
            "paneId": self.pane_id,
            "title": self.title,
            "cwd": self.cwd,
            "mode": self.mode,
            "stale": self.stale,
            "paneGeneration": self.pane_generation,
            "bindingConfidence": self.binding_confidence,
            "providerSessionId": self.provider_session_id,
            "agent": self.agent,
            "agentState": self.agent_state,
            "frameAgeMs": self.frame_age_ms,
            "observedAtUtc": self.observed_at_utc,
            "frameHash": self.frame_hash,
            "ansiText": self.ansi_text,
            "plainText": self.plain_text,
            "lines": self.lines,
            "strippedControls": dict(self.stripped_controls),
            "popoutSupported": self.popout_supported,
            "attachCommand": self.attach_command,
        }
        if self.error:
            payload["error"] = self.error
        return payload


class TerminalMuxAdapter(ABC):
    """Base contract implemented by each modular terminal/multiplexer adapter."""

    adapter_id: str
    adapter_name: str

    @abstractmethod
    def probe_capabilities(self) -> AdapterCapabilities:
        """Report installed binary, server readiness, and supported actions."""

    @abstractmethod
    def discover_panes(self) -> list[TerminalPaneInfo]:
        """Discover live panes or sessions strictly read-only."""

    @abstractmethod
    def observe_frame(
        self,
        pane_id: str,
        *,
        camera_safe: bool = False,
        expected_generation: str | None = None,
    ) -> TerminalFrame:
        """Capture and sanitize an observational frame for one pane."""

    @abstractmethod
    def popout_pane(
        self,
        pane_id: str,
        discovered_panes: list[TerminalPaneInfo],
    ) -> dict[str, Any]:
        """Focus a verified external pane or return a safe attach command."""


# ---------------------------------------------------------------------------
# Camera Safe display-only masking (never mutates underlying source data)
# ---------------------------------------------------------------------------

_HOME_PATH_RE = re.compile(r"(/(?:Users|home)/)([A-Za-z0-9._-]+)")
_TAILNET_IP_RE = re.compile(
    r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|sk-ant-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}|AIza[0-9A-Za-z_-]{20,})\b"
)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_LOCAL_HOST_LAN_RE = re.compile(r"\b[A-Za-z0-9_-]+(?:\.lan|\.local)\b")


def _local_host_short() -> str:
    try:
        host = socket.gethostname().strip()
        if not host:
            return ""
        return host.split(".")[0]
    except Exception:
        return ""


_LOCAL_USER = os.environ.get("USER") or ""
_LOCAL_HOST = _local_host_short()


def mask_camera_safe_text(text: str) -> str:
    """Apply display-only Camera Safe masking to terminal text, paths, and titles."""
    if not text:
        return text
    out = _HOME_PATH_RE.sub(r"\1[redacted]", text)
    out = _TAILNET_IP_RE.sub("[tailnet-ip]", out)
    out = _BEARER_RE.sub(r"\1[redacted-token]", out)
    out = _SECRET_TOKEN_RE.sub("[redacted-token]", out)
    out = _EMAIL_RE.sub("[redacted-email]", out)
    out = _LOCAL_HOST_LAN_RE.sub("[local-host]", out)
    if _LOCAL_HOST and len(_LOCAL_HOST) >= 4:
        out = re.sub(
            rf"\b{re.escape(_LOCAL_HOST)}\b",
            "[local-host]",
            out,
            flags=re.IGNORECASE,
        )
    if _LOCAL_USER and len(_LOCAL_USER) >= 3:
        out = re.sub(
            rf"\b{re.escape(_LOCAL_USER)}\b",
            "[user]",
            out,
            flags=re.IGNORECASE,
        )
    return out


# ---------------------------------------------------------------------------
# ANSI Security Sanitizer + Structured Color-Segment Parser
# ---------------------------------------------------------------------------

# Standard 16-color terminal palette (readable on dark terminal surface)
_ANSI_16_HEX: tuple[str, ...] = (
    "#1e222a",  # 0 black
    "#e06c75",  # 1 red
    "#7ec699",  # 2 green
    "#e5c07b",  # 3 yellow
    "#7aa2f7",  # 4 blue
    "#bb9af7",  # 5 magenta
    "#7dcfff",  # 6 cyan
    "#c8ccd4",  # 7 white
    "#5c6370",  # 8 bright black
    "#ff7a93",  # 9 bright red
    "#9ece6a",  # 10 bright green
    "#ff9e64",  # 11 bright yellow
    "#89b4fa",  # 12 bright blue
    "#cba6f7",  # 13 bright magenta
    "#94e2d5",  # 14 bright cyan
    "#f2f4f8",  # 15 bright white
)

_CUBE_LEVELS: tuple[int, ...] = (0, 95, 135, 175, 215, 255)


def _ansi_256_to_hex(index: int) -> str | None:
    if index < 0 or index > 255:
        return None
    if index < 16:
        return _ANSI_16_HEX[index]
    if index < 232:
        offset = index - 16
        r = _CUBE_LEVELS[offset // 36]
        g = _CUBE_LEVELS[(offset % 36) // 6]
        b = _CUBE_LEVELS[offset % 6]
        return f"#{r:02x}{g:02x}{b:02x}"
    gray = 8 + (index - 232) * 10
    return f"#{gray:02x}{gray:02x}{gray:02x}"


def _rgb_to_hex(r: int, g: int, b: int) -> str | None:
    if 0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255:
        return f"#{r:02x}{g:02x}{b:02x}"
    return None


# Escape matching regex (ordered so multi-byte control strings match completely first)
_ESCAPE_TOKEN_RE = re.compile(
    r"(?:"
    r"(?P<osc>(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?)"
    r"|(?P<dcs>(?:\x1bP|\x90)[\s\S]*?(?:\x1b\\|\x9c|\x07|$))"
    r"|(?P<apc>(?:\x1b_|\x9f)[\s\S]*?(?:\x1b\\|\x9c|\x07|$))"
    r"|(?P<pm>(?:\x1b\^|\x9e)[\s\S]*?(?:\x1b\\|\x9c|\x07|$))"
    r"|(?P<sos>(?:\x1bX|\x98)[\s\S]*?(?:\x1b\\|\x9c|\x07|$))"
    r"|(?P<csi>(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~])"
    r"|(?P<charset>\x1b[()*+./][0-9A-Za-z])"
    r"|(?P<esc_other>\x1b[@-Z\\-_])"
    r")"
)

_UNSAFE_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x80-\x9f]")


def _classify_osc(seq: str) -> str:
    body = seq[2:] if seq.startswith("\x1b]") else seq[1:]
    if body.startswith("52;") or body == "52":
        return "osc52_clipboard"
    if body.startswith("8;") or body == "8":
        return "osc8_hyperlink"
    if body.startswith(("0;", "1;", "2;")):
        return "osc_title"
    return "osc_other"


def _parse_int(val: str) -> int | None:
    if not val:
        return 0
    if not val.isdigit():
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _apply_sgr_params(param_str: str, style: dict[str, Any]) -> bool:
    """Apply safe SGR parameters (supporting both ';' and ':' extended color forms)."""
    if not param_str:
        style.clear()
        return True
    if not re.fullmatch(r"[0-9;:]*", param_str):
        return False

    tokens = param_str.split(";")
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if ":" in tok:
            parts = tok.split(":")
            head = _parse_int(parts[0])
            if head in (38, 48):
                target = "fg" if head == 38 else "bg"
                mode = _parse_int(parts[1]) if len(parts) > 1 else None
                if mode == 5 and len(parts) >= 3:
                    color_idx = _parse_int(parts[2])
                    if color_idx is not None:
                        hex_color = _ansi_256_to_hex(color_idx)
                        if hex_color:
                            style[target] = hex_color
                elif mode == 2:
                    # ISO-8613-6 allows 38:2:colorspace:r:g:b (6 parts) or 38:2:r:g:b (5 parts)
                    if len(parts) >= 6:
                        r = _parse_int(parts[3])
                        g = _parse_int(parts[4])
                        b = _parse_int(parts[5])
                    elif len(parts) == 5:
                        r = _parse_int(parts[2])
                        g = _parse_int(parts[3])
                        b = _parse_int(parts[4])
                    else:
                        r = g = b = None
                    if r is not None and g is not None and b is not None:
                        hex_color = _rgb_to_hex(r, g, b)
                        if hex_color:
                            style[target] = hex_color
            idx += 1
            continue

        code = _parse_int(tok)
        if code is None:
            idx += 1
            continue

        if code == 0:
            style.clear()
        elif code == 1:
            style["bold"] = True
        elif code == 2:
            style["dim"] = True
        elif code == 3:
            style["italic"] = True
        elif code == 4:
            style["underline"] = True
        elif code == 7:
            style["inverse"] = True
        elif code == 9:
            style["strike"] = True
        elif code == 22:
            style.pop("bold", None)
            style.pop("dim", None)
        elif code == 23:
            style.pop("italic", None)
        elif code == 24:
            style.pop("underline", None)
        elif code == 27:
            style.pop("inverse", None)
        elif code == 29:
            style.pop("strike", None)
        elif 30 <= code <= 37:
            style["fg"] = _ANSI_16_HEX[code - 30]
        elif code == 39:
            style.pop("fg", None)
        elif 40 <= code <= 47:
            style["bg"] = _ANSI_16_HEX[code - 40]
        elif code == 49:
            style.pop("bg", None)
        elif 90 <= code <= 97:
            style["fg"] = _ANSI_16_HEX[8 + (code - 90)]
        elif 100 <= code <= 107:
            style["bg"] = _ANSI_16_HEX[8 + (code - 100)]
        elif code in (38, 48):
            target = "fg" if code == 38 else "bg"
            mode = _parse_int(tokens[idx + 1]) if idx + 1 < n else None
            if mode == 5 and idx + 2 < n:
                color_idx = _parse_int(tokens[idx + 2])
                if color_idx is not None:
                    hex_color = _ansi_256_to_hex(color_idx)
                    if hex_color:
                        style[target] = hex_color
                idx += 2
            elif mode == 2 and idx + 4 < n:
                r = _parse_int(tokens[idx + 2])
                g = _parse_int(tokens[idx + 3])
                b = _parse_int(tokens[idx + 4])
                if r is not None and g is not None and b is not None:
                    hex_color = _rgb_to_hex(r, g, b)
                    if hex_color:
                        style[target] = hex_color
                idx += 4
        idx += 1
    return True


def _style_signature(style: dict[str, Any]) -> tuple[Any, ...]:
    return (
        style.get("fg"),
        style.get("bg"),
        bool(style.get("bold")),
        bool(style.get("dim")),
        bool(style.get("italic")),
        bool(style.get("underline")),
        bool(style.get("inverse")),
        bool(style.get("strike")),
    )


def _normalize_sgr_ansi(param_str: str) -> str:
    """Return canonical ESC[...m sequence for preserved SGR."""
    return f"\x1b[{param_str}m"


def sanitize_terminal_frame(
    raw: str,
    camera_safe: bool = False,
    *,
    max_lines: int = 200,
) -> dict[str, Any]:
    """Strip untrusted escape payloads while preserving safe SGR color spans.

    Strips:
    - OSC 52 clipboard read/write
    - OSC 8 hyperlink sequences (keeps visible anchor text)
    - OSC 0/1/2 window/icon titles and other OSC controls
    - DCS, APC, PM, SOS control strings
    - Non-SGR CSI controls (cursor movement, clear, window manipulation)
    - Charset designation and stray C0/C1 controls

    Preserves:
    - Safe SGR styling (16-color, 256-color, 24-bit truecolor in both ';' and ':'
      formats, bold/dim/italic/underline/inverse/strike) in `ansiText` and in
      structured `lines` segments for React rendering.
    """
    if not raw:
        empty_hash = hashlib.sha256(b"").hexdigest()
        return {
            "ansiText": "",
            "plainText": "",
            "lines": [],
            "strippedControls": {},
            "frameHash": empty_hash,
            "lineCount": 0,
        }

    # Normalize CRLF first; stray CR overwrites will be handled per line cleanly.
    normalized = raw.replace("\r\n", "\n")

    stripped_counts: dict[str, int] = {}

    def _bump(kind: str) -> None:
        stripped_counts[kind] = stripped_counts.get(kind, 0) + 1

    # Single-pass scan producing sanitized ANSI tokens + raw styled segments per line
    sanitized_ansi_chunks: list[str] = []
    # Each line holds list of (text, style_copy)
    raw_lines: list[list[tuple[str, dict[str, Any]]]] = [[]]
    current_style: dict[str, Any] = {}

    def _emit_text(chunk: str) -> None:
        if not chunk:
            return
        cleaned = _UNSAFE_CTRL_RE.sub("", chunk)
        if len(cleaned) != len(chunk):
            _bump("ctrl_char")
        if not cleaned:
            return
        if camera_safe:
            cleaned = mask_camera_safe_text(cleaned)
        parts = cleaned.split("\n")
        for p_idx, part in enumerate(parts):
            if p_idx > 0:
                sanitized_ansi_chunks.append("\n")
                raw_lines.append([])
            if "\r" in part:
                # Keep final non-empty carriage-return redraw segment on the same line
                cr_parts = part.split("\r")
                non_empty_after = [seg for seg in cr_parts[1:] if seg]
                if non_empty_after:
                    part = non_empty_after[-1]
                    raw_lines[-1] = []
                else:
                    part = cr_parts[0]
            if not part:
                continue
            sanitized_ansi_chunks.append(part)
            cur_line = raw_lines[-1]
            if cur_line and _style_signature(cur_line[-1][1]) == _style_signature(current_style):
                prev_text, prev_style = cur_line[-1]
                cur_line[-1] = (prev_text + part, prev_style)
            else:
                cur_line.append((part, dict(current_style)))

    pos = 0
    for match in _ESCAPE_TOKEN_RE.finditer(normalized):
        start, end = match.span()
        if start > pos:
            _emit_text(normalized[pos:start])
        pos = end

        kind = match.lastgroup
        token = match.group(0)
        if kind == "osc":
            _bump(_classify_osc(token))
        elif kind == "dcs":
            _bump("dcs_payload")
        elif kind == "apc":
            _bump("apc_payload")
        elif kind == "pm":
            _bump("pm_payload")
        elif kind == "sos":
            _bump("sos_payload")
        elif kind == "charset":
            _bump("charset_escape")
        elif kind == "esc_other":
            _bump("esc_other")
        elif kind == "csi":
            # Extract parameters and final byte from CSI sequence
            body = token[2:] if token.startswith("\x1b[") else token[1:]
            final_byte = body[-1] if body else ""
            params = body[:-1]
            if final_byte == "m" and _apply_sgr_params(params, current_style):
                sanitized_ansi_chunks.append(_normalize_sgr_ansi(params))
            else:
                _bump("csi_non_sgr")

    if pos < len(normalized):
        _emit_text(normalized[pos:])

    # Trim trailing completely empty lines while keeping meaningful structure
    while len(raw_lines) > 1 and not raw_lines[-1]:
        raw_lines.pop()

    # Bound to most recent `max_lines` lines for responsive UI painting
    if max_lines > 0 and len(raw_lines) > max_lines:
        raw_lines = raw_lines[-max_lines:]

    structured_lines: list[dict[str, Any]] = []
    plain_lines: list[str] = []
    for line_idx, segs in enumerate(raw_lines, start=1):
        line_text = "".join(t for t, _ in segs)
        plain_lines.append(line_text)
        out_segs: list[dict[str, Any]] = []
        for seg_text, seg_style in segs:
            entry: dict[str, Any] = {"text": seg_text}
            if seg_style.get("fg"):
                entry["fg"] = seg_style["fg"]
            if seg_style.get("bg"):
                entry["bg"] = seg_style["bg"]
            for flag in ("bold", "dim", "italic", "underline", "inverse", "strike"):
                if seg_style.get(flag):
                    entry[flag] = True
            out_segs.append(entry)
        structured_lines.append(
            {
                "lineNumber": line_idx,
                "text": line_text,
                "segments": out_segs,
            }
        )

    ansi_text = "".join(sanitized_ansi_chunks)
    if max_lines > 0:
        ansi_lines = ansi_text.split("\n")
        if len(ansi_lines) > max_lines:
            ansi_text = "\n".join(ansi_lines[-max_lines:])
    plain_text = "\n".join(plain_lines)
    frame_hash = hashlib.sha256(ansi_text.encode("utf-8", errors="replace")).hexdigest()

    return {
        "ansiText": ansi_text,
        "plainText": plain_text,
        "lines": structured_lines,
        "strippedControls": stripped_counts,
        "frameHash": frame_hash,
        "lineCount": len(structured_lines),
    }
