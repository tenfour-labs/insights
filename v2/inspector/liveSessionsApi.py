"""Unified Live Sessions discovery, tailing, and SSE streaming across all local providers.

Surfaces every active or recently active agent session on the machine in one list,
whether coordinated in a Teamup run or running independently:
  - Live terminal panes via v2/terminal (Herdr, WezTerm, tmux, Zellij)
  - Claude Code JSONL transcripts (~/.claude/projects/*/*.jsonl)
  - Codex rollout JSONL transcripts (~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl)
  - Antigravity (Gemini) transcripts (~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl)
  - Gemini CLI & Hermes local session stores when present
  - Active/recent Teamup run roots (cross-linked by rootId and providerSessionId)

Security & integrity rules:
  - Strictly read-only: never writes to provider files, terminals, or boards.
  - Every transcriptPath is canonicalized and confined to explicit local agent roots.
  - Preserves model reasoning text and raw opaque provider metadata verbatim (INV-02).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HOME = Path.home()
CLAUDE_PROJECTS_DIR = HOME / ".claude" / "projects"
CODEX_SESSIONS_DIR = HOME / ".codex" / "sessions"
ANTIGRAVITY_BRAIN_DIR = HOME / ".gemini" / "antigravity-cli" / "brain"
GEMINI_CLI_DIR = HOME / ".gemini" / "tmp"
HERMES_SESSIONS_DIR = HOME / ".hermes" / "sessions"
LIVE_CORPUS_DIR = HOME / "data" / "aiCorpus" / "live"

ALLOWED_SESSION_ROOTS: tuple[Path, ...] = (
    CLAUDE_PROJECTS_DIR,
    CODEX_SESSIONS_DIR,
    ANTIGRAVITY_BRAIN_DIR,
    GEMINI_CLI_DIR,
    HERMES_SESSIONS_DIR,
    LIVE_CORPUS_DIR,
)

INLINE_TEXT_CAP = 250_000
ACTIVE_THRESHOLD_SEC = 75.0
RECENT_THRESHOLD_SEC = 900.0
MAX_PROMPT_CHARS = 32_000
HERDR_PANE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_-]{0,63}$")
WEZTERM_PANE_ID_RE = re.compile(r"^[0-9]{1,10}$")
_UNSAFE_SEND_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SENSITIVE_HOME_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".docker", ".netrc", ".config"})

CmdRunner = Callable[[list[str], float], tuple[int, str, str]]


def _resolve_cli_binary(name: str, extra_paths: tuple[str, ...] = ()) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for raw in extra_paths:
        p = Path(raw).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def is_herdr_available(herdr_bin: str | None = None) -> bool:
    """Report whether the optional Herdr CLI is installed, without running it.

    Looks where the chat launch functions look: PATH, then the usual install directories.
    An explicit ``herdr_bin`` counts only when it is an executable file.
    """
    if herdr_bin:
        candidate = Path(herdr_bin).expanduser()
        return candidate.is_file() and os.access(candidate, os.X_OK)
    return (
        _resolve_cli_binary(
            "herdr",
            ("~/.local/bin/herdr", "/opt/homebrew/bin/herdr", "/usr/local/bin/herdr"),
        )
        is not None
    )


def _run_cli(argv: list[str], timeout_s: float = 8.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=max(0.5, float(timeout_s)),
            check=False,
        )
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out after {timeout_s:.1f}s"
    except OSError as exc:
        return 127, "", str(exc)


def _iso_from_epoch(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _clean_session_label(raw: str) -> str:
    """Strip harness XML wrapper tags like <USER_REQUEST> or <local-command-caveat> to surface real human titles."""
    if not raw:
        return ""
    s = re.sub(
        r"<(?:local-command-caveat|system-reminder|CONTEXT_SUMMARY|command-message)[^>]*>[\s\S]*?</(?:local-command-caveat|system-reminder|CONTEXT_SUMMARY|command-message)>",
        " ",
        raw,
        flags=re.I,
    )
    s = re.sub(r"</?(?:USER_REQUEST|CONTEXT_SUMMARY|local-command-caveat|command-name|command-args)[^>]*>", " ", s, flags=re.I)
    for line in s.splitlines():
        cand = " ".join(line.split()).strip()
        if not cand or cand.startswith("# ") or cand.startswith("<"):
            continue
        return cand[:96]
    return ""


def _norm_ts(val: Any) -> str | None:
    if isinstance(val, str) and val.strip():
        s = val.strip()
        if "T" in s:
            return s
    if isinstance(val, (int, float)) and val > 1_000_000_000:
        sec = val / 1000.0 if val > 1_000_000_000_000 else float(val)
        return _iso_from_epoch(sec)
    return None


def _mask_path(path_str: str | None, camera_safe: bool) -> str:
    if not path_str:
        return ""
    if not camera_safe:
        return path_str
    parts = [p for p in Path(path_str).parts if p and p != "/"]
    return f"~/workspace/{parts[-1]}" if parts else "~/workspace"


def _validate_session_path(raw_path: str, allowed_roots: tuple[Path, ...] = ALLOWED_SESSION_ROOTS) -> Path | None:
    if not raw_path or "\x00" in raw_path:
        return None
    try:
        resolved = Path(raw_path).expanduser().resolve()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    for root in allowed_roots:
        try:
            root_res = root.expanduser().resolve()
        except OSError:
            continue
        if resolved == root_res or root_res in resolved.parents:
            return resolved
    return None


def _read_head_and_tail_lines(path: Path, head_bytes: int = 32_768, tail_bytes: int = 98_304) -> tuple[list[str], list[str], int]:
    """Read head and tail lines quickly without scanning multi-megabyte files end-to-end."""
    try:
        size = path.stat().st_size
    except OSError:
        return [], [], 0
    if size <= 0:
        return [], [], 0
    try:
        with path.open("rb") as fh:
            head_raw = fh.read(min(size, head_bytes))
            head_lines = head_raw.decode("utf-8", errors="replace").splitlines()
            if size <= tail_bytes:
                tail_lines = head_lines
            else:
                fh.seek(max(0, size - tail_bytes))
                tail_raw = fh.read(tail_bytes)
                decoded = tail_raw.decode("utf-8", errors="replace").splitlines()
                # Drop potentially truncated first line after arbitrary byte seek
                tail_lines = decoded[1:] if len(decoded) > 1 else decoded
        return head_lines, tail_lines, size
    except OSError:
        return [], [], 0


def _decode_claude_line(obj: dict[str, Any], line_no: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    ts = _norm_ts(obj.get("timestamp"))
    etype = str(obj.get("type") or "")
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
    model = str(msg.get("model") or obj.get("model") or "")
    content = msg.get("content")

    if etype == "assistant" and isinstance(content, list):
        for idx, blk in enumerate(content):
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "")
            if btype in ("thinking", "redacted_thinking"):
                txt = str(blk.get("thinking") or "")
                opaque = []
                if isinstance(blk.get("signature"), str) and blk["signature"]:
                    sig = blk["signature"]
                    opaque.append({
                        "field": "signature",
                        "chars": len(sig),
                        "bytes": len(sig.encode("utf-8", "replace")),
                        "sha256": hashlib.sha256(sig.encode("utf-8", "replace")).hexdigest()[:16],
                    })
                if isinstance(blk.get("data"), str) and blk["data"]:
                    raw_d = blk["data"]
                    opaque.append({
                        "field": "redacted_thinking.data",
                        "chars": len(raw_d),
                        "bytes": len(raw_d.encode("utf-8", "replace")),
                        "sha256": hashlib.sha256(raw_d.encode("utf-8", "replace")).hexdigest()[:16],
                    })
                out.append({
                    "eventId": f"live-claude-{line_no}-{idx}",
                    "lineNo": line_no,
                    "tsUtc": ts,
                    "role": "assistant",
                    "kind": "thinking",
                    "model": model,
                    "text": txt[:INLINE_TEXT_CAP],
                    "opaqueFields": opaque,
                })
            elif btype == "tool_use":
                tname = str(blk.get("name") or "tool")
                inp = blk.get("input")
                inp_str = json.dumps(inp, ensure_ascii=False) if inp is not None else ""
                out.append({
                    "eventId": f"live-claude-{line_no}-{idx}",
                    "lineNo": line_no,
                    "tsUtc": ts,
                    "role": "assistant",
                    "kind": "tool_call",
                    "model": model,
                    "text": f"{tname} {inp_str}"[:INLINE_TEXT_CAP],
                    "opaqueFields": [],
                })
            elif btype == "text":
                txt = str(blk.get("text") or "")
                if txt:
                    out.append({
                        "eventId": f"live-claude-{line_no}-{idx}",
                        "lineNo": line_no,
                        "tsUtc": ts,
                        "role": "assistant",
                        "kind": "message",
                        "model": model,
                        "text": txt[:INLINE_TEXT_CAP],
                        "opaqueFields": [],
                    })
        return out

    if etype == "user":
        if isinstance(content, str) and content.strip():
            out.append({
                "eventId": f"live-claude-{line_no}-0",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "user",
                "kind": "message",
                "model": model,
                "text": content[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
        elif isinstance(content, list):
            for idx, blk in enumerate(content):
                if not isinstance(blk, dict):
                    continue
                btype = str(blk.get("type") or "")
                if btype == "tool_result":
                    raw_c = blk.get("content")
                    txt = raw_c if isinstance(raw_c, str) else json.dumps(raw_c, ensure_ascii=False)
                    out.append({
                        "eventId": f"live-claude-{line_no}-{idx}",
                        "lineNo": line_no,
                        "tsUtc": ts,
                        "role": "tool",
                        "kind": "tool_result",
                        "model": model,
                        "text": txt[:INLINE_TEXT_CAP],
                        "opaqueFields": [],
                    })
                elif btype == "text" and blk.get("text"):
                    out.append({
                        "eventId": f"live-claude-{line_no}-{idx}",
                        "lineNo": line_no,
                        "tsUtc": ts,
                        "role": "user",
                        "kind": "message",
                        "model": model,
                        "text": str(blk["text"])[:INLINE_TEXT_CAP],
                        "opaqueFields": [],
                    })
        return out

    if etype == "system":
        txt = str(obj.get("content") or obj.get("message") or obj.get("summary") or "").strip()
        if txt:
            out.append({
                "eventId": f"live-claude-{line_no}-sys",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "system",
                "kind": "system_prompt",
                "model": model,
                "text": txt[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
        return out

    if etype == "attachment":
        att = obj.get("attachment") if isinstance(obj.get("attachment"), dict) else {}
        if att.get("type") == "prompt_snapshot" and isinstance(att.get("systemPrompt"), list):
            parts = [str(b.get("text") or "") for b in att["systemPrompt"] if isinstance(b, dict) and b.get("text")]
            txt = "\n".join(parts).strip()
            if txt:
                out.append({
                    "eventId": f"live-claude-{line_no}-sp",
                    "lineNo": line_no,
                    "tsUtc": ts,
                    "role": "system",
                    "kind": "system_prompt",
                    "model": model,
                    "text": txt[:INLINE_TEXT_CAP],
                    "opaqueFields": [],
                })
        return out

    if etype == "summary":
        txt = str(obj.get("summary") or "").strip()
        if txt:
            out.append({
                "eventId": f"live-claude-{line_no}-meta",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "meta",
                "kind": "meta",
                "model": model,
                "text": txt[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
    return out


def _decode_codex_line(obj: dict[str, Any], line_no: int, current_model: str) -> tuple[list[dict[str, Any]], str]:
    out: list[dict[str, Any]] = []
    ts = _norm_ts(obj.get("timestamp"))
    etype = str(obj.get("type") or "")
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

    if etype == "turn_context":
        m = str(payload.get("model") or "")
        if m:
            current_model = m
        return out, current_model

    if etype == "response_item":
        ptype = str(payload.get("type") or "")
        if ptype == "reasoning":
            parts = []
            for s in payload.get("summary") or []:
                if isinstance(s, dict) and s.get("text"):
                    parts.append(str(s["text"]))
                elif isinstance(s, str) and s:
                    parts.append(s)
            txt = "\n".join(parts)
            opaque = []
            enc = payload.get("encrypted_content")
            if isinstance(enc, str) and enc:
                opaque.append({
                    "field": "encrypted_content",
                    "chars": len(enc),
                    "bytes": len(enc.encode("utf-8", "replace")),
                    "sha256": hashlib.sha256(enc.encode("utf-8", "replace")).hexdigest()[:16],
                })
            out.append({
                "eventId": f"live-codex-{line_no}-0",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "assistant",
                "kind": "thinking",
                "model": current_model,
                "text": txt[:INLINE_TEXT_CAP],
                "opaqueFields": opaque,
            })
        elif ptype == "message":
            role = str(payload.get("role") or "assistant")
            parts = []
            for blk in payload.get("content") or []:
                if isinstance(blk, dict) and blk.get("text"):
                    parts.append(str(blk["text"]))
            txt = "\n".join(parts)
            if txt:
                msg_kind = "system_prompt" if role in ("system", "developer") else "message"
                out.append({
                    "eventId": f"live-codex-{line_no}-0",
                    "lineNo": line_no,
                    "tsUtc": ts,
                    "role": role,
                    "kind": msg_kind,
                    "model": current_model,
                    "text": txt[:INLINE_TEXT_CAP],
                    "opaqueFields": [],
                })
        elif ptype in ("function_call", "custom_tool_call"):
            tname = str(payload.get("name") or ptype)
            args = payload.get("arguments") or payload.get("input") or ""
            args_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            out.append({
                "eventId": f"live-codex-{line_no}-0",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "assistant",
                "kind": "tool_call",
                "model": current_model,
                "text": f"{tname} {args_str}"[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
        elif ptype in ("function_call_output", "custom_tool_call_output"):
            raw_o = payload.get("output") or ""
            txt = raw_o if isinstance(raw_o, str) else json.dumps(raw_o, ensure_ascii=False)
            out.append({
                "eventId": f"live-codex-{line_no}-0",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "tool",
                "kind": "tool_result",
                "model": current_model,
                "text": txt[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
    elif etype == "event_msg":
        ptype = str(payload.get("type") or "")
        if ptype == "user_message" and payload.get("message"):
            out.append({
                "eventId": f"live-codex-{line_no}-0",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "user",
                "kind": "message",
                "model": current_model,
                "text": str(payload["message"])[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
    return out, current_model


def _decode_antigravity_line(obj: dict[str, Any], line_no: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    ts = _norm_ts(obj.get("created_at") or obj.get("timestamp"))
    kind = str(obj.get("type") or "").lower()
    source = str(obj.get("source") or "").upper()
    model = str(obj.get("model") or "gemini-4-neon-xhigh")

    if kind == "user_input" or source == "USER":
        txt = str(obj.get("content") or obj.get("text") or obj.get("message") or "").strip()
        if txt:
            out.append({
                "eventId": f"live-agy-{line_no}-0",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "user",
                "kind": "message",
                "model": model,
                "text": txt[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
    elif kind == "planner_response":
        thought = str(obj.get("thinking") or "").strip()
        if thought:
            out.append({
                "eventId": f"live-agy-{line_no}-t",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "assistant",
                "kind": "thinking",
                "model": model,
                "text": thought[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
        resp = str(obj.get("response") or obj.get("content") or "").strip()
        if resp:
            out.append({
                "eventId": f"live-agy-{line_no}-r",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "assistant",
                "kind": "message",
                "model": model,
                "text": resp[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
        for idx, tc in enumerate(obj.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            name = str(tc.get("name") or tc.get("tool_name") or "tool")
            args = tc.get("args") or tc.get("arguments") or {}
            out.append({
                "eventId": f"live-agy-{line_no}-tc{idx}",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "assistant",
                "kind": "tool_call",
                "model": model,
                "text": f"{name} {json.dumps(args, ensure_ascii=False)}"[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
    elif kind in ("tool_response", "generic", "run_command", "view_file", "edit_file", "write_file"):
        name = str(obj.get("tool_name") or obj.get("name") or "")
        res = obj.get("content") or obj.get("response") or obj.get("output") or ""
        txt = res if isinstance(res, str) else json.dumps(res, ensure_ascii=False)
        txt = txt.strip()
        if txt:
            out.append({
                "eventId": f"live-agy-{line_no}-tr",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "tool",
                "kind": "tool_result",
                "model": model,
                "text": (f"{name}: {txt}" if name else txt)[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
    elif kind == "system_message":
        txt = str(obj.get("content") or obj.get("text") or "").strip()
        if txt:
            out.append({
                "eventId": f"live-agy-{line_no}-sys",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "system",
                "kind": "system_message",
                "model": model,
                "text": txt[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
    elif kind in ("checkpoint", "metadata", "context_summary", "compaction_summary"):
        txt = str(obj.get("content") or obj.get("summary") or obj.get("text") or "").strip()
        if txt:
            out.append({
                "eventId": f"live-agy-{line_no}-meta",
                "lineNo": line_no,
                "tsUtc": ts,
                "role": "meta",
                "kind": "meta",
                "model": model,
                "text": txt[:INLINE_TEXT_CAP],
                "opaqueFields": [],
            })
    return out


def _detect_format(path: Path) -> str:
    s = str(path)
    if "/.claude/" in s:
        return "claude"
    if "/.codex/" in s:
        return "codex"
    if "/antigravity-cli/" in s:
        return "antigravity"
    return "codex"


def _summarize_session_file(path: Path, provider_family: str, product: str, now_ep: float, camera_safe: bool) -> dict[str, Any] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    head_lines, tail_lines, size_bytes = _read_head_and_tail_lines(path)
    if not head_lines and not tail_lines:
        return None

    session_id = path.stem
    if product == "antigravity":
        # .../brain/<conversation-id>/.system_generated/logs/transcript.jsonl
        try:
            session_id = path.parents[2].name
        except IndexError:
            pass
    elif product == "codex" and session_id.startswith("rollout-"):
        # rollout-YYYY-MM-DDTHH-MM-SS-<uuid>
        parts = session_id.split("-")
        if len(parts) >= 9:
            session_id = "-".join(parts[-5:])

    cwd = ""
    model = ""
    label = ""
    last_ts = _iso_from_epoch(st.st_mtime)
    last_kind = "meta"
    last_preview = ""

    for raw in head_lines[:30]:
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if not cwd:
            c = obj.get("cwd") or (obj.get("payload") or {}).get("cwd") if isinstance(obj.get("payload"), dict) else obj.get("cwd")
            if isinstance(c, str) and c:
                cwd = c
        if product == "claudeCode":
            if obj.get("sessionId") and isinstance(obj["sessionId"], str):
                session_id = obj["sessionId"]
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            if not model and msg.get("model"):
                model = str(msg["model"])
            if not label and obj.get("type") == "user":
                c = msg.get("content")
                if isinstance(c, str) and c.strip():
                    label = _clean_session_label(c)
        elif product == "codex":
            pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if obj.get("type") == "session_meta" and pl.get("id"):
                session_id = str(pl["id"])
            if obj.get("type") == "turn_context" and pl.get("model"):
                model = str(pl["model"])
            if not label and obj.get("type") == "event_msg" and pl.get("type") == "user_message":
                txt = str(pl.get("message") or "").strip()
                if txt:
                    label = _clean_session_label(txt)
        elif product == "antigravity":
            if not model and obj.get("model"):
                model = str(obj["model"])
            if not label and str(obj.get("type") or "").lower() == "user_input":
                txt = str(obj.get("content") or obj.get("text") or obj.get("message") or "").strip()
                if txt:
                    label = _clean_session_label(txt)

    cur_model = model
    for idx, raw in enumerate(reversed(tail_lines[-40:])):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if product == "claudeCode":
            evs = _decode_claude_line(obj, idx + 1)
        elif product == "codex":
            evs, cur_model = _decode_codex_line(obj, idx + 1, cur_model)
        else:
            evs = _decode_antigravity_line(obj, idx + 1)
        if cur_model and not model:
            model = cur_model
        if evs:
            ev = evs[-1]
            if ev.get("model"):
                model = str(ev["model"])
            if ev.get("tsUtc"):
                last_ts = str(ev["tsUtc"])
            last_kind = str(ev.get("kind") or "meta")
            txt = str(ev.get("text") or "").strip()
            if txt:
                last_preview = " ".join(txt.split())[:180]
            elif ev.get("opaqueFields"):
                f = ev["opaqueFields"][0]
                last_preview = f"[{f['field']} · {f['bytes']} B]"
            break

    age_sec = max(0.0, now_ep - st.st_mtime)
    state = "live" if age_sec <= ACTIVE_THRESHOLD_SEC else ("recent" if age_sec <= RECENT_THRESHOLD_SEC else "idle")
    if not label:
        label = f"{Path(cwd).name or product} · {session_id[:8]}"

    return {
        "id": f"{product}:{session_id}",
        "provider": provider_family,
        "product": product,
        "sessionId": session_id,
        "label": label if not camera_safe else f"{product} session {session_id[:6]}",
        "cwd": _mask_path(cwd, camera_safe),
        "model": model or ("gemini-4-neon-xhigh" if product == "antigravity" else ""),
        "state": state,
        "lastTsUtc": last_ts,
        "ageSec": round(age_sec, 1),
        "sizeBytes": size_bytes,
        "lastKind": last_kind,
        "lastPreview": "[Camera Safe active]" if camera_safe and last_preview else last_preview,
        "transcriptPath": str(path),
        "terminal": None,
        "teamupRootId": None,
    }


def _scan_recent_files(root: Path, pattern: str, cutoff_ep: float, limit: int = 36) -> list[Path]:
    if not root.is_dir():
        return []
    found: list[tuple[float, Path]] = []
    try:
        for p in root.glob(pattern):
            if not p.is_file():
                continue
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if mt >= cutoff_ep:
                found.append((mt, p))
    except OSError:
        return []
    found.sort(key=lambda item: item[0], reverse=True)
    return [p for _, p in found[:limit]]


def _find_transcript_by_session_id(
    psid: str,
    agent: str,
    *,
    claude_dir: Path,
    codex_dir: Path,
    antigravity_dir: Path,
) -> tuple[Path, str, str] | None:
    """Resolve a live pane's exact providerSessionId to its on-disk JSONL even if older than window_minutes."""
    if not psid or "/" in psid or "\\" in psid or ".." in psid:
        return None
    ag = (agent or "").lower()
    if ag in ("agy", "gemini", "antigravity"):
        cand = antigravity_dir / psid / ".system_generated" / "logs" / "transcript.jsonl"
        if cand.is_file():
            return cand, "gemini", "antigravity"
    if "claude" in ag and claude_dir.is_dir():
        for cand in claude_dir.glob(f"*/{psid}.jsonl"):
            if cand.is_file():
                return cand, "claude", "claudeCode"
    if "codex" in ag and codex_dir.is_dir():
        for cand in codex_dir.glob(f"*/*/*{psid}.jsonl"):
            if cand.is_file():
                return cand, "codex", "codex"
    return None


def list_live_sessions(
    *,
    window_minutes: int = 240,
    camera_safe: bool = False,
    terminal_discovery: dict[str, Any] | None = None,
    teamup_roots: list[dict[str, Any]] | None = None,
    claude_dir: Path = CLAUDE_PROJECTS_DIR,
    codex_dir: Path = CODEX_SESSIONS_DIR,
    antigravity_dir: Path = ANTIGRAVITY_BRAIN_DIR,
) -> dict[str, Any]:
    """Return unified active and recent sessions across all providers + terminal panes."""
    t0 = time.perf_counter()
    now_ep = time.time()
    cutoff_ep = now_ep - max(5, min(10_080, int(window_minutes))) * 60

    sessions_by_sid: dict[str, dict[str, Any]] = {}
    items: list[dict[str, Any]] = []

    # 1. Scan Claude Code, Codex, and Antigravity live transcripts
    scan_specs = [
        (claude_dir, "*/*.jsonl", "claude", "claudeCode"),
        (codex_dir, "*/*/*/rollout-*.jsonl", "codex", "codex"),
        (antigravity_dir, "*/.system_generated/logs/transcript.jsonl", "gemini", "antigravity"),
    ]
    for base_dir, glob_pat, family, product in scan_specs:
        for fp in _scan_recent_files(base_dir, glob_pat, cutoff_ep, limit=24):
            # Skip subagent sidecar files when parent exists cleanly
            if product == "claudeCode" and "subagents" in fp.parts:
                continue
            entry = _summarize_session_file(fp, family, product, now_ep, camera_safe)
            if not entry:
                continue
            sid = entry["sessionId"]
            prev = sessions_by_sid.get(sid)
            if prev is None or entry["ageSec"] < prev["ageSec"]:
                sessions_by_sid[sid] = entry

    # 2. Cross-link live terminal panes (Herdr / WezTerm / tmux / Zellij)
    panes = list((terminal_discovery or {}).get("panes") or [])
    adapters = list((terminal_discovery or {}).get("adapters") or [])
    adapter_by_id = {str(a.get("id") or ""): a for a in adapters}
    unmatched_panes: list[dict[str, Any]] = []

    for pane in panes:
        if not isinstance(pane, dict):
            continue
        agent = str(pane.get("agent") or "").lower()
        psid = str(pane.get("providerSessionId") or "").strip()
        aid = str(pane.get("adapter") or "")
        ainfo = adapter_by_id.get(aid) or {}
        term_info = {
            "adapter": aid,
            "adapterName": str(ainfo.get("name") or aid),
            "paneId": str(pane.get("paneId") or ""),
            "title": str(pane.get("title") or pane.get("paneId") or ""),
            "cwd": _mask_path(pane.get("cwd"), camera_safe),
            "agent": agent or None,
            "agentState": pane.get("agentState"),
            "focused": bool(pane.get("focused")),
            "canPopOut": bool(ainfo.get("canPopOut")),
        }
        if psid and psid not in sessions_by_sid:
            resolved = _find_transcript_by_session_id(
                psid,
                agent,
                claude_dir=claude_dir,
                codex_dir=codex_dir,
                antigravity_dir=antigravity_dir,
            )
            if resolved is not None:
                fp, fam, prod = resolved
                entry = _summarize_session_file(fp, fam, prod, now_ep, camera_safe)
                if entry:
                    sessions_by_sid[entry["sessionId"]] = entry
                    psid = entry["sessionId"]

        if psid and psid in sessions_by_sid:
            target = sessions_by_sid[psid]
            target["terminal"] = term_info
            if str(pane.get("agentState") or "").lower() in ("busy", "running", "streaming", "working"):
                target["state"] = "live"
            continue

        # Only include standalone panes that actually host an interactive AI agent (never passive shell windows).
        if agent:
            family = (
                "claude" if "claude" in agent else
                "codex" if "codex" in agent else
                "gemini" if agent in ("agy", "gemini", "antigravity") else
                "hermes" if "hermes" in agent else
                "other"
            )
            unmatched_panes.append({
                "id": f"term:{aid}:{term_info['paneId']}",
                "provider": family,
                "product": agent or aid,
                "sessionId": psid or term_info["paneId"],
                "label": term_info["title"] or f"{aid} pane {term_info['paneId']}",
                "cwd": term_info["cwd"],
                "model": "",
                "state": "live" if str(pane.get("agentState") or "").lower() in ("busy", "running", "working") or pane.get("focused") else "recent",
                "lastTsUtc": _iso_from_epoch(now_ep),
                "ageSec": 0.0 if pane.get("focused") else 10.0,
                "sizeBytes": 0,
                "lastKind": "terminal",
                "lastPreview": f"{term_info['adapterName']} agent · {term_info['agentState'] or 'ready'}",
                "transcriptPath": None,
                "terminal": term_info,
                "teamupRootId": None,
            })

    # 3. Cross-link live Teamup roots if provided
    for root in teamup_roots or []:
        if not isinstance(root, dict):
            continue
        rid = str(root.get("rootId") or "")
        if not rid or root.get("source") != "live":
            continue
        latest_ts = root.get("latestTsUtc")
        if latest_ts:
            # Mark any matching cwd session or add summary link if recent
            repo_name = str(root.get("repoName") or "")
            for s in sessions_by_sid.values():
                if not s["teamupRootId"] and repo_name and repo_name in (s.get("cwd") or ""):
                    s["teamupRootId"] = rid

    items.extend(sessions_by_sid.values())
    items.extend(unmatched_panes)

    state_rank = {"live": 0, "recent": 1, "idle": 2}
    # Prefer rich AI transcript sessions ahead of generic shell terminal panes at the same liveness tier.
    items.sort(key=lambda x: (state_rank.get(x["state"], 9), 0 if x["transcriptPath"] else 1, x["ageSec"]))

    live_count = sum(1 for x in items if x["state"] == "live")
    return {
        "ok": True,
        "generatedAtUtc": _iso_from_epoch(now_ep),
        "windowMinutes": window_minutes,
        "liveCount": live_count,
        "total": len(items),
        "sessions": items,
        "adapters": adapters,
        "queryMs": round((time.perf_counter() - t0) * 1000.0, 1),
    }


_STREAM_OVERLAP_BYTES = 4096


def _parse_stream_cursor(raw_cursor: str | None) -> tuple[int, int] | None:
    """Parse `<line>:<sub_index>` SSE cursor into (line_no, sub_index)."""
    if not raw_cursor:
        return None
    text = str(raw_cursor).strip()
    if ":" not in text:
        try:
            return max(0, int(text)), -1
        except ValueError:
            return None
    left, right = text.split(":", 1)
    try:
        return max(0, int(left)), int(right)
    except ValueError:
        return None


def _read_complete_jsonl_lines(path: Path) -> tuple[list[tuple[int, int, int, bytes]], int, int, bytes]:
    """Read complete JSONL lines on UTF-8/newline boundaries without advancing past partial final writes.

    Returns `(complete_lines, committed_bytes, inode, tail_overlap_bytes)` where each line tuple is
    `(line_no, start_byte, end_byte, raw_bytes_without_newline)`.
    """
    st = path.stat()
    inode = int(st.st_ino)
    raw = path.read_bytes()
    if not raw:
        return [], 0, inode, b""

    parts = raw.split(b"\n")
    has_trailing_nl = raw.endswith(b"\n")
    terminated = parts[:-1]
    trailing = b"" if has_trailing_nl else parts[-1]

    lines: list[tuple[int, int, int, bytes]] = []
    offset = 0
    for idx, chunk in enumerate(terminated, start=1):
        start_b = offset
        end_b = offset + len(chunk) + 1
        offset = end_b
        clean = chunk[:-1] if chunk.endswith(b"\r") else chunk
        lines.append((idx, start_b, end_b, clean))

    committed = offset
    if trailing:
        # Only commit a non-newline-terminated final line if it is complete UTF-8 and valid JSON object.
        try:
            trailing_str = trailing.decode("utf-8")
            parsed_tail = json.loads(trailing_str.strip()) if trailing_str.strip() else None
            if isinstance(parsed_tail, dict):
                start_b = offset
                end_b = offset + len(trailing)
                lines.append((len(lines) + 1, start_b, end_b, trailing))
                committed = end_b
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass

    overlap = raw[max(0, committed - _STREAM_OVERLAP_BYTES) : committed]
    return lines, committed, inode, overlap


def tail_live_session(
    raw_path: str,
    *,
    limit: int = 120,
    since_line: int = 0,
    since_cursor: str | None = None,
    camera_safe: bool = False,
    allowed_roots: tuple[Path, ...] = ALLOWED_SESSION_ROOTS,
) -> dict[str, Any]:
    """Decode complete JSONL events strictly after since_line / since_cursor without skipping partial writes."""
    t0 = time.perf_counter()
    path = _validate_session_path(raw_path, allowed_roots=allowed_roots)
    if path is None:
        return {"ok": False, "status": 400, "error": "Session transcript path is invalid or outside allowed roots."}

    fmt = _detect_format(path)
    try:
        complete_lines, committed_bytes, inode, overlap = _read_complete_jsonl_lines(path)
    except OSError as exc:
        return {"ok": False, "status": 500, "error": str(exc)}

    total_lines = len(complete_lines)
    current_model = ""
    if fmt == "codex":
        for _, _, _, raw_b in complete_lines[:40]:
            try:
                obj = json.loads(raw_b.decode("utf-8", errors="replace"))
                if isinstance(obj, dict) and obj.get("type") == "turn_context":
                    m = (obj.get("payload") or {}).get("model")
                    if m:
                        current_model = str(m)
            except json.JSONDecodeError:
                pass

    parsed_cur = _parse_stream_cursor(since_cursor)
    if parsed_cur is not None:
        cur_line, cur_sub = parsed_cur
    else:
        cur_line, cur_sub = max(0, int(since_line)), -1

    events: list[dict[str, Any]] = []
    is_initial = cur_line == 0 and cur_sub < 0
    if is_initial and total_lines > 0:
        scan_start = max(0, total_lines - max(limit * 4, 240))
    elif cur_sub >= 0 and cur_line > 0:
        # Include cur_line so sub-events with subIndex > cur_sub on that line are recovered
        scan_start = max(0, cur_line - 1)
    else:
        scan_start = cur_line

    for zero_i in range(scan_start, total_lines):
        line_no, _start_b, end_b, raw_b = complete_lines[zero_i]
        raw = raw_b.decode("utf-8", errors="replace").strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if fmt == "claude":
            decoded = _decode_claude_line(obj, line_no)
        elif fmt == "codex":
            decoded, current_model = _decode_codex_line(obj, line_no, current_model)
        else:
            decoded = _decode_antigravity_line(obj, line_no)
        total_sub = len(decoded)
        for sub_idx, ev in enumerate(decoded):
            if cur_sub >= 0 and line_no == cur_line and sub_idx <= cur_sub:
                continue
            if camera_safe and ev.get("text"):
                ev["text"] = f"[Camera Safe active: {len(ev['text'])} chars]"
            ev["subIndex"] = sub_idx
            ev["lineEndByte"] = end_b
            ev["cursor"] = f"{line_no}:{sub_idx}"
            # Safe legacy nextLine only advances to line_no on the final sub-event of line_no
            ev["safeNextLine"] = line_no if (sub_idx == total_sub - 1) else max(0, line_no - 1)
            events.append(ev)

    if is_initial and len(events) > limit:
        events = events[-limit:]

    last_cursor = events[-1]["cursor"] if events else f"{total_lines}:-1"
    return {
        "ok": True,
        "path": str(path),
        "format": fmt,
        "totalLines": total_lines,
        "nextLine": total_lines,
        "cursor": last_cursor,
        "committedBytes": committed_bytes,
        "inode": inode,
        "overlapSha256": hashlib.sha256(overlap).hexdigest() if overlap else "",
        "events": events,
        "queryMs": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def _sse_chunk(event: str, payload: dict[str, Any], *, event_id: str | None = None) -> str:
    prefix = f"id: {event_id}\n" if event_id else ""
    return f"{prefix}event: {event}\ndata: {json.dumps(payload, separators=(',', ':'), ensure_ascii=False)}\n\n"


def iter_live_session_stream(
    raw_path: str,
    *,
    since_line: int = 0,
    since_cursor: str | None = None,
    camera_safe: bool = False,
    stop_event: threading.Event | None = None,
    poll_interval_s: float = 0.5,
    heartbeat_interval_s: float = 15.0,
    max_events: int | None = None,
    allowed_roots: tuple[Path, ...] = ALLOWED_SESSION_ROOTS,
) -> Iterator[str]:
    """Stream complete newly appended events with per-event cursors and explicit reset on rotation."""
    path = _validate_session_path(raw_path, allowed_roots=allowed_roots)
    if path is None:
        yield _sse_chunk("error", {"ok": False, "error": "Invalid session transcript path."})
        return

    local_stop = stop_event or threading.Event()
    parsed_cur = _parse_stream_cursor(since_cursor)
    if parsed_cur is not None:
        cursor_line, cursor_sub = parsed_cur
    else:
        cursor_line, cursor_sub = max(0, int(since_line)), -1

    emitted = 0
    last_hb = time.monotonic()
    last_inode = 0
    last_committed = 0
    last_overlap = b""

    def _cur_str() -> str:
        return f"{cursor_line}:{cursor_sub}"

    if cursor_line == 0 and cursor_sub < 0:
        snap = tail_live_session(str(path), limit=80, since_line=0, camera_safe=camera_safe, allowed_roots=allowed_roots)
        cursor_line = int(snap.get("nextLine") or 0)
        cursor_sub = -1
        last_inode = int(snap.get("inode") or 0)
        last_committed = int(snap.get("committedBytes") or 0)
        try:
            _, _, _, last_overlap = _read_complete_jsonl_lines(path)
        except OSError:
            last_overlap = b""
        yield _sse_chunk("snapshot", snap, event_id=str(snap.get("cursor") or _cur_str()))
        emitted += 1
        if max_events and emitted >= max_events:
            return
    else:
        try:
            _, last_committed, last_inode, last_overlap = _read_complete_jsonl_lines(path)
        except OSError:
            pass

    while not local_stop.is_set():
        if local_stop.wait(max(0.05, float(poll_interval_s))):
            break

        try:
            complete_lines, committed_bytes, inode, cur_overlap = _read_complete_jsonl_lines(path)
        except OSError as exc:
            yield _sse_chunk("error", {"ok": False, "error": str(exc)})
            return

        total_lines = len(complete_lines)
        rotated = False
        if total_lines < cursor_line:
            rotated = True
        elif last_inode and inode != last_inode:
            rotated = True
        elif last_committed and committed_bytes < last_committed:
            rotated = True
        elif last_committed and last_overlap and committed_bytes >= last_committed:
            try:
                span = len(last_overlap)
                with path.open("rb") as chk_fh:
                    chk_fh.seek(last_committed - span)
                    live_span = chk_fh.read(span)
                if live_span != last_overlap:
                    rotated = True
            except OSError:
                rotated = True

        if rotated:
            snap = tail_live_session(str(path), limit=80, since_line=0, camera_safe=camera_safe, allowed_roots=allowed_roots)
            cursor_line = int(snap.get("nextLine") or 0)
            cursor_sub = -1
            last_inode = int(snap.get("inode") or 0)
            last_committed = int(snap.get("committedBytes") or 0)
            last_overlap = cur_overlap
            yield _sse_chunk("reset", snap, event_id=str(snap.get("cursor") or _cur_str()))
            emitted += 1
            if max_events and emitted >= max_events:
                return
            last_hb = time.monotonic()
            continue

        last_inode = inode
        last_committed = committed_bytes
        last_overlap = cur_overlap

        delta = tail_live_session(
            str(path),
            limit=200,
            since_line=cursor_line,
            since_cursor=_cur_str(),
            camera_safe=camera_safe,
            allowed_roots=allowed_roots,
        )
        if not delta.get("ok"):
            yield _sse_chunk("error", delta)
            return

        new_events = delta.get("events") or []
        if new_events:
            for ev in new_events:
                ev_line = int(ev.get("line") or cursor_line)
                ev_sub = int(ev.get("subIndex") or 0)
                ev_cursor = str(ev.get("cursor") or f"{ev_line}:{ev_sub}")
                safe_next = int(ev.get("safeNextLine") if ev.get("safeNextLine") is not None else ev_line)
                cursor_line = ev_line
                cursor_sub = ev_sub
                yield _sse_chunk(
                    "live_event",
                    {"event": ev, "nextLine": safe_next, "cursor": ev_cursor},
                    event_id=ev_cursor,
                )
                emitted += 1
                if max_events and emitted >= max_events:
                    return
            # All events through total_lines were delivered cleanly
            cursor_line = int(delta.get("nextLine") or cursor_line)
            cursor_sub = -1
            last_hb = time.monotonic()
        else:
            if total_lines > cursor_line:
                cursor_line = total_lines
                cursor_sub = -1
            if (time.monotonic() - last_hb) >= heartbeat_interval_s:
                last_hb = time.monotonic()
                yield _sse_chunk("heartbeat", {"tsUtc": _iso_from_epoch(time.time()), "nextLine": cursor_line, "cursor": _cur_str()})


DEFAULT_TELEMETRY_DB = LIVE_CORPUS_DIR / "telemetry.sqlite"
DEFAULT_WATCHER_CONFIG = LIVE_CORPUS_DIR / "watcherConfig.json"
DEFAULT_DRAFT_SPOOL = LIVE_CORPUS_DIR / "draftEvents.jsonl"


def _load_allowlist(config_path: Path = DEFAULT_WATCHER_CONFIG) -> list[Path]:
    defaults = [
        HOME / "projects" / "active",
        HOME / "projects" / "active" / "corpus-warehouse",
        HOME / "projects" / "active" / "traceCompanion",
        HOME / "projects" / "active" / "agentOS",
    ]
    if not config_path.is_file():
        return defaults
    try:
        doc = json.loads(config_path.read_text(encoding="utf-8", errors="replace"))
        raw = doc.get("workspace_allowlist")
        if isinstance(raw, list) and raw:
            return [Path(str(p)).expanduser().resolve() for p in raw if isinstance(p, str) and p.strip()]
    except Exception:
        pass
    return defaults


def record_transient_draft(
    *,
    workspace_path: str,
    artifact_key: str,
    content_text: str,
    spool_path: Path = DEFAULT_DRAFT_SPOOL,
    config_path: Path = DEFAULT_WATCHER_CONFIG,
) -> dict[str, Any]:
    """Append a Decision 2A allowlisted composer draft to draftEvents.jsonl for DPO edit-pair capture."""
    ws_raw = (workspace_path or "").strip()
    art = (artifact_key or "").strip()[:128]
    text = str(content_text or "")
    if not ws_raw or not art or not text.strip():
        return {"ok": False, "status": 400, "error": "workspacePath, artifactKey, and contentText are required."}
    try:
        ws_res = Path(ws_raw).expanduser().resolve()
    except OSError:
        return {"ok": False, "status": 400, "error": "Invalid workspacePath."}
    allowed = _load_allowlist(config_path)
    if not any(ws_res == base or base in ws_res.parents for base in allowed):
        return {"ok": False, "status": 403, "error": "Workspace is outside watcherConfig.json allowlist."}

    now_iso = _iso_from_epoch(time.time())
    rec = {
        "ts_utc": now_iso,
        "workspace_path": str(ws_res),
        "artifact_key": art,
        "content_text": text[:64_000],
    }
    spool_path.parent.mkdir(parents=True, exist_ok=True)
    with spool_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    return {
        "ok": True,
        "recordedAtUtc": now_iso,
        "workspacePath": str(ws_res),
        "artifactKey": art,
        "chars": len(rec["content_text"]),
    }


def build_return_digest(
    *,
    sessions_payload: dict[str, Any],
    telemetry_db: Path = DEFAULT_TELEMETRY_DB,
    camera_safe: bool = False,
) -> dict[str, Any]:
    """Build the quiet Return-After-Away digest using deterministic sortReport witnesses and repetition evidence."""
    from control import reportSort  # local import keeps liveSessionsApi lightweight

    t0 = time.perf_counter()
    sessions = list(sessions_payload.get("sessions") or [])

    ready_turns: list[dict[str, Any]] = []
    continuing_autonomously: list[dict[str, Any]] = []
    repeated_failures: list[dict[str, Any]] = []
    sort_counts = {"human": 0, "agent": 0, "nobody": 0}

    for s in sessions:
        age = float(s.get("ageSec") or 0.0)
        if age > 240 * 60:
            continue
        last_kind = str(s.get("lastKind") or "")
        term = s.get("terminal") if isinstance(s.get("terminal"), dict) else None
        term_state = str((term or {}).get("agentState") or "").lower()
        approval_pending = bool(
            (term or {}).get("approvalPending")
            or term_state in ("blocked", "approval", "needs_approval", "needs_input")
        )

        # Scan recent captured tool completions on active/recent JSONL sessions (never auto-kills!)
        sess_reps: list[dict[str, Any]] = []
        raw_path = s.get("path")
        if isinstance(raw_path, str) and raw_path.strip() and age <= 120 * 60:
            cand = Path(raw_path)
            if cand.is_file():
                sess_reps = reportSort.scan_jsonl_repetitions(
                    cand,
                    scope_id=str(s.get("id") or s.get("sessionId") or cand.name),
                    camera_safe=camera_safe,
                )
                for rep in sess_reps:
                    rep_enriched = dict(rep)
                    rep_enriched["sessionId"] = s.get("sessionId")
                    rep_enriched["liveId"] = s.get("id")
                    rep_enriched["provider"] = s.get("provider")
                    rep_enriched["label"] = s.get("label")
                    repeated_failures.append(rep_enriched)

        decision = reportSort.sort_session_witnesses(
            {
                "approvalPending": approval_pending,
                "repetitionCount": len(sess_reps),
                "terminalAgentState": term_state,
                "sessionState": s.get("state") or "",
                "lastKind": last_kind,
                "hasTerminal": bool(term),
                "ageSec": age,
                "hasBlockingBoard": bool(s.get("hasBlockingBoard")),
            }
        )
        turn_owner = str(decision.get("whoseTurn") or "nobody")
        sort_counts[turn_owner] = sort_counts.get(turn_owner, 0) + 1

        if decision["needsHumanNow"]:
            ready_turns.append({
                "id": s["id"],
                "provider": s["provider"],
                "product": s["product"],
                "sessionId": s["sessionId"],
                "label": s["label"],
                "model": s.get("model") or "",
                "waitingSec": round(age, 1),
                "lastPreview": s.get("lastPreview") or "",
                "teamupRootId": s.get("teamupRootId"),
                "sortRule": decision["rule"],
                "whoseTurn": decision["whoseTurn"],
                "sortReason": decision["reason"],
                "repetitionCount": len(sess_reps),
                "repetitions": sess_reps[:2],
            })
        elif decision["continuesAutonomously"]:
            continuing_autonomously.append({
                "id": s["id"],
                "provider": s["provider"],
                "sessionId": s["sessionId"],
                "label": s["label"],
                "model": s.get("model") or "",
                "sortRule": decision["rule"],
                "reason": decision["reason"],
            })

    rule_priority = {
        "rule:captain-gate": 0,
        "rule:blocking-decision": 1,
        "rule:repeated-failure": 2,
        "rule:answer-ready": 3,
    }
    ready_turns.sort(key=lambda r: (rule_priority.get(str(r.get("sortRule")), 9), r["waitingSec"]))
    repeated_failures.sort(key=lambda n: (-int(n.get("count") or 0), str(n.get("identity") or "")))

    watcher: dict[str, Any] = {
        "available": False,
        "status": "offline",
        "lastHeartbeatUtc": None,
        "counts": {
            "focusIntervals": 0,
            "idleIntervals": 0,
            "voiceEvents": 0,
            "voiceNullDuration": 0,
            "voiceEmptyDrops": 0,
            "shellEvents": 0,
            "shellFailures": 0,
            "transientDrafts": 0,
            "rigTransitions": 0,
        },
        "attributedPanes": [],
        "recentShellFailures": [],
    }

    if telemetry_db.is_file():
        try:
            con = sqlite3.connect(f"file:{telemetry_db}?mode=ro", uri=True, timeout=3.0)
            con.row_factory = sqlite3.Row
            try:
                meta = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM watcher_meta")}
                watcher["available"] = True
                watcher["status"] = meta.get("status") or "unknown"
                watcher["lastHeartbeatUtc"] = meta.get("last_heartbeat_utc")
                c = watcher["counts"]
                c["focusIntervals"] = int(con.execute("SELECT count(*) FROM focus_intervals").fetchone()[0])
                c["idleIntervals"] = int(con.execute("SELECT count(*) FROM idle_intervals").fetchone()[0])
                c["voiceEvents"] = int(con.execute("SELECT count(*) FROM voice_events").fetchone()[0])
                c["voiceNullDuration"] = int(
                    con.execute("SELECT count(*) FROM voice_events WHERE audio_seconds IS NULL").fetchone()[0]
                )
                c["voiceEmptyDrops"] = int(
                    con.execute("SELECT count(*) FROM voice_events WHERE status = 'empty_recording'").fetchone()[0]
                )
                c["shellEvents"] = int(con.execute("SELECT count(*) FROM shell_events").fetchone()[0])
                c["shellFailures"] = int(
                    con.execute("SELECT count(*) FROM shell_events WHERE exit_code != 0").fetchone()[0]
                )
                c["transientDrafts"] = int(con.execute("SELECT count(*) FROM transient_drafts").fetchone()[0])
                c["rigTransitions"] = int(con.execute("SELECT count(*) FROM rig_transitions").fetchone()[0])

                # Herdr-pane attribution if columns exist
                cols = {r[1] for r in con.execute("PRAGMA table_info(focus_intervals)")}
                if "terminal_pane_id" in cols:
                    rows = con.execute(
                        """
                        SELECT terminal_pane_id, coalesce(terminal_agent, '') AS agent,
                               coalesce(terminal_cwd, '') AS cwd,
                               count(*) AS intervals,
                               round(sum(duration_ms) / 60000.0, 1) AS minutes
                        FROM focus_intervals
                        WHERE terminal_pane_id IS NOT NULL AND terminal_pane_id != ''
                        GROUP BY 1, 2, 3
                        ORDER BY minutes DESC
                        LIMIT 6
                        """
                    ).fetchall()
                    watcher["attributedPanes"] = [
                        {
                            "paneId": r["terminal_pane_id"],
                            "agent": r["agent"] or "shell",
                            "cwd": _mask_path(r["cwd"], camera_safe),
                            "intervals": int(r["intervals"]),
                            "minutes": float(r["minutes"] or 0.0),
                        }
                        for r in rows
                    ]

                fail_rows = con.execute(
                    """
                    SELECT ts_utc, cwd, git_branch, exit_code, duration_ms, command_redacted
                    FROM shell_events
                    WHERE exit_code != 0
                    ORDER BY id DESC
                    LIMIT 6
                    """
                ).fetchall()
                watcher["recentShellFailures"] = [
                    {
                        "tsUtc": r["ts_utc"],
                        "cwd": _mask_path(r["cwd"], camera_safe),
                        "branch": r["git_branch"] or "",
                        "exitCode": int(r["exit_code"]),
                        "durationMs": int(r["duration_ms"]),
                        "command": "[Camera Safe active]" if camera_safe else str(r["command_redacted"] or "")[:120],
                    }
                    for r in fail_rows
                ]
            finally:
                con.close()
        except sqlite3.Error:
            pass

    return {
        "ok": True,
        "generatedAtUtc": _iso_from_epoch(time.time()),
        "readyTurns": ready_turns[:10],
        "readyCount": len(ready_turns),
        "continuingAutonomously": continuing_autonomously[:10],
        "continuingCount": len(continuing_autonomously),
        "repeatedFailures": repeated_failures[:8],
        "sortSummary": {
            "human": sort_counts["human"],
            "agent": sort_counts["agent"],
            "nobody": sort_counts["nobody"],
            "repeatedFailureCount": len(repeated_failures),
        },
        "fiveQuestions": {
            "needsHumanActionNow": ready_turns[:5],
            "continuesAutonomously": continuing_autonomously[:5],
            "repeatedFailures": repeated_failures[:5],
            "recentShellFailuresCount": len(watcher.get("recentShellFailures") or []),
            "watcherStatus": watcher.get("status") or "offline",
        },
        "watcher": watcher,
        "queryMs": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def send_live_session_prompt(
    *,
    adapter: str,
    pane_id: str,
    text: str,
    cmd_runner: CmdRunner = _run_cli,
    herdr_bin: str | None = None,
    wezterm_bin: str | None = None,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Dispatch an interactive chat prompt straight into a live Herdr or WezTerm agent pane."""
    aid = (adapter or "").strip().lower()
    pid = (pane_id or "").strip()
    raw_text = str(text or "")
    if _UNSAFE_SEND_CTRL_RE.search(raw_text):
        return {"ok": False, "status": 400, "error": "Message text contains disallowed control characters."}
    clean_text = raw_text.strip()
    if not clean_text:
        return {"ok": False, "status": 400, "error": "Message text is required."}
    if len(clean_text) > MAX_PROMPT_CHARS:
        return {"ok": False, "status": 400, "error": f"Message exceeds {MAX_PROMPT_CHARS} character limit."}

    if aid == "herdr":
        if not pid or not HERDR_PANE_ID_RE.fullmatch(pid):
            return {"ok": False, "status": 400, "error": "Invalid Herdr paneId."}
        binary = herdr_bin or _resolve_cli_binary(
            "herdr",
            ("~/.local/bin/herdr", "/opt/homebrew/bin/herdr", "/usr/local/bin/herdr"),
        )
        if not binary:
            return {"ok": False, "status": 503, "error": "Herdr CLI binary not found."}

        rc, stdout, stderr = cmd_runner([binary, "agent", "prompt", "--", pid, clean_text], timeout_s)
        if rc != 0:
            err_msg = (stderr or stdout or f"herdr agent prompt exited with code {rc}").strip()
            try:
                parsed = json.loads(stdout or stderr)
                if isinstance(parsed, dict) and parsed.get("error"):
                    err_obj = parsed["error"]
                    err_msg = str(err_obj.get("message") or err_obj) if isinstance(err_obj, dict) else str(err_obj)
            except Exception:
                pass
            return {
                "ok": False,
                "status": 409 if "blocked" in err_msg.lower() else 502,
                "adapter": "herdr",
                "paneId": pid,
                "error": err_msg,
            }
        return {
            "ok": True,
            "adapter": "herdr",
            "paneId": pid,
            "deliveredAtUtc": _iso_from_epoch(time.time()),
            "chars": len(clean_text),
            "detail": (stdout.strip()[:240] or "Delivered to Herdr agent"),
        }

    if aid == "wezterm":
        if not pid or not WEZTERM_PANE_ID_RE.fullmatch(pid):
            return {"ok": False, "status": 400, "error": "Invalid WezTerm paneId."}
        binary = wezterm_bin or _resolve_cli_binary(
            "wezterm",
            ("/opt/homebrew/bin/wezterm", "/usr/local/bin/wezterm", "/Applications/WezTerm.app/Contents/MacOS/wezterm"),
        )
        if not binary:
            return {"ok": False, "status": 503, "error": "WezTerm CLI binary not found."}
        rc, stdout, stderr = cmd_runner(
            [binary, "cli", "send-text", "--pane-id", pid, "--no-paste", "--", clean_text + "\r"],
            timeout_s,
        )
        if rc != 0:
            return {
                "ok": False,
                "status": 502,
                "adapter": "wezterm",
                "paneId": pid,
                "error": (stderr or stdout or f"wezterm cli send-text exited with code {rc}").strip(),
            }
        return {
            "ok": True,
            "adapter": "wezterm",
            "paneId": pid,
            "deliveredAtUtc": _iso_from_epoch(time.time()),
            "chars": len(clean_text),
            "detail": "Delivered to WezTerm pane",
        }

    return {"ok": False, "status": 400, "error": f"Interactive send is not supported for adapter '{aid}'."}


def interrupt_live_session(
    *,
    adapter: str,
    pane_id: str,
    cmd_runner: CmdRunner = _run_cli,
    herdr_bin: str | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Send Ctrl-C interrupt to an active Herdr agent pane."""
    aid = (adapter or "").strip().lower()
    pid = (pane_id or "").strip()
    if aid != "herdr" or not pid or not HERDR_PANE_ID_RE.fullmatch(pid):
        return {"ok": False, "status": 400, "error": "Interrupt requires a valid Herdr paneId."}
    binary = herdr_bin or _resolve_cli_binary(
        "herdr",
        ("~/.local/bin/herdr", "/opt/homebrew/bin/herdr", "/usr/local/bin/herdr"),
    )
    if not binary:
        return {"ok": False, "status": 503, "error": "Herdr CLI binary not found."}
    rc, stdout, stderr = cmd_runner([binary, "agent", "send-keys", pid, "C-c"], timeout_s)
    if rc != 0:
        return {
            "ok": False,
            "status": 502,
            "adapter": "herdr",
            "paneId": pid,
            "error": (stderr or stdout or f"herdr agent send-keys exited with code {rc}").strip(),
        }
    return {
        "ok": True,
        "adapter": "herdr",
        "paneId": pid,
        "interruptedAtUtc": _iso_from_epoch(time.time()),
        "detail": "Sent Ctrl-C to Herdr agent",
    }


_SAFE_CLI_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,95}$")
_PROVIDER_TO_HERDR_KIND: dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "agy": "agy",
    "gemini": "agy",
    "hermes": "hermes",
}


def _extract_pane_id_from_herdr_json(raw_stdout: str) -> str | None:
    if not raw_stdout or not raw_stdout.strip():
        return None
    try:
        doc = json.loads(raw_stdout)
    except json.JSONDecodeError:
        m = re.search(r"\b(w\d+:p[A-Za-z0-9_-]+)\b", raw_stdout)
        return m.group(1) if m else None
    if not isinstance(doc, dict):
        return None
    res = doc.get("result") if isinstance(doc.get("result"), dict) else doc
    for key in ("pane_id", "active_pane_id", "focused_pane_id"):
        val = res.get(key)
        if isinstance(val, str) and HERDR_PANE_ID_RE.fullmatch(val.strip()):
            return val.strip()
    for nested_key in ("pane", "tab"):
        sub = res.get(nested_key)
        if isinstance(sub, dict):
            for key in ("pane_id", "active_pane_id"):
                val = sub.get(key)
                if isinstance(val, str) and HERDR_PANE_ID_RE.fullmatch(val.strip()):
                    return val.strip()
            pids = sub.get("pane_ids")
            if isinstance(pids, list) and pids and isinstance(pids[0], str):
                if HERDR_PANE_ID_RE.fullmatch(pids[0].strip()):
                    return pids[0].strip()
    return None


def start_live_chat(
    *,
    provider: str,
    objective: str,
    repo_path: str = "",
    model: str = "",
    effort: str = "",
    fast_mode: bool | None = None,
    cmd_runner: CmdRunner = _run_cli,
    herdr_bin: str | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Launch a standard single-model interactive chat in Herdr (never a multi-agent Teamup)."""
    prov = (provider or "").strip().lower()
    kind = _PROVIDER_TO_HERDR_KIND.get(prov)
    if not kind:
        return {"ok": False, "status": 400, "error": f"Unsupported chat provider '{provider}'."}

    raw_prompt = str(objective or "")
    if _UNSAFE_SEND_CTRL_RE.search(raw_prompt):
        return {"ok": False, "status": 400, "error": "Message text contains disallowed control characters."}
    clean_prompt = raw_prompt.strip()
    if not clean_prompt:
        return {"ok": False, "status": 400, "error": "Message text is required."}
    if len(clean_prompt) > MAX_PROMPT_CHARS:
        return {"ok": False, "status": 400, "error": f"Message exceeds {MAX_PROMPT_CHARS} character limit."}

    clean_model = (model or "").strip()
    if clean_model and not _SAFE_CLI_TOKEN_RE.fullmatch(clean_model):
        return {"ok": False, "status": 400, "error": "Invalid model identifier."}
    clean_effort = (effort or "").strip().lower()
    if clean_effort and not _SAFE_CLI_TOKEN_RE.fullmatch(clean_effort):
        return {"ok": False, "status": 400, "error": "Invalid effort level."}

    cwd_path = HOME
    if repo_path and repo_path.strip():
        try:
            cand = Path(repo_path).expanduser().resolve()
        except OSError:
            return {"ok": False, "status": 400, "error": "Invalid repoPath."}
        if not cand.is_dir():
            return {"ok": False, "status": 400, "error": f"Repository directory not found: {repo_path}"}
        home_res = HOME.resolve()
        if cand != home_res and home_res not in cand.parents:
            return {"ok": False, "status": 403, "error": "repoPath must reside under the current user's home directory."}
        rel_parts = cand.relative_to(home_res).parts if cand != home_res else ()
        if rel_parts and rel_parts[0] in _SENSITIVE_HOME_DIRS:
            return {"ok": False, "status": 403, "error": f"Refusing sensitive directory as repoPath: {rel_parts[0]}"}
        cwd_path = cand

    binary = herdr_bin or _resolve_cli_binary(
        "herdr",
        ("~/.local/bin/herdr", "/opt/homebrew/bin/herdr", "/usr/local/bin/herdr"),
    )
    if not binary:
        return {"ok": False, "status": 503, "error": "Herdr CLI binary not found; install or start Herdr to launch standard chats."}

    # 1. Create an isolated Herdr tab in cwd_path without stealing focus
    tab_label = f"{kind}:{cwd_path.name}"[:40]
    rc_tab, out_tab, err_tab = cmd_runner(
        [binary, "tab", "create", "--cwd", str(cwd_path), "--label", tab_label, "--no-focus"],
        min(8.0, timeout_s),
    )
    if rc_tab != 0:
        return {
            "ok": False,
            "status": 502,
            "error": (err_tab or out_tab or "Failed to create Herdr tab (is `herdr server` running?).").strip(),
        }

    pane_id = _extract_pane_id_from_herdr_json(out_tab)
    if not pane_id:
        return {"ok": False, "status": 502, "error": f"Herdr tab create did not return a paneId: {out_tab[:180]}"}

    # 2. Build provider-specific model, effort, and fast-mode flags
    agent_args: list[str] = []
    if kind == "claude":
        if clean_model:
            agent_args.extend(["--model", clean_model])
        if clean_effort:
            agent_args.extend(["--effort", clean_effort])
    elif kind == "codex":
        if clean_model:
            agent_args.extend(["-m", clean_model])
        if clean_effort:
            agent_args.extend(["-c", f"model_reasoning_effort={clean_effort}"])
        if fast_mode is True:
            agent_args.extend(["-c", 'service_tier="priority"'])
        elif fast_mode is False:
            agent_args.extend(["-c", 'service_tier="default"'])
    elif kind == "agy":
        if clean_model:
            agent_args.extend(["--model", clean_model])
        if clean_effort:
            agent_args.extend(["--effort", clean_effort])
    elif kind == "hermes":
        if clean_model:
            agent_args.extend(["-m", clean_model])
        if clean_effort:
            agent_args.extend(["--reasoning", clean_effort])

    start_argv = [
        binary,
        "agent",
        "start",
        f"{kind}-{pane_id.replace(':', '-')}",
        "--kind",
        kind,
        "--pane",
        pane_id,
        "--timeout",
        "25000",
    ]
    if agent_args:
        start_argv.append("--")
        start_argv.extend(agent_args)

    rc_start, out_start, err_start = cmd_runner(start_argv, timeout_s)
    if rc_start != 0:
        return {
            "ok": False,
            "status": 502,
            "paneId": pane_id,
            "error": (err_start or out_start or f"herdr agent start failed with code {rc_start}").strip(),
        }

    # 3. Deliver the opening user prompt directly into the interactive agent pane
    rc_send, out_send, err_send = cmd_runner([binary, "agent", "prompt", "--", pane_id, clean_prompt], min(10.0, timeout_s))
    if rc_send != 0:
        return {
            "ok": False,
            "status": 502,
            "paneId": pane_id,
            "error": (err_send or out_send or f"herdr agent prompt failed with code {rc_send}").strip(),
        }

    return {
        "ok": True,
        "mode": "standard_chat",
        "adapter": "herdr",
        "paneId": pane_id,
        "provider": prov,
        "kind": kind,
        "model": clean_model,
        "effort": clean_effort,
        "fastMode": fast_mode,
        "cwd": str(cwd_path),
        "startedAtUtc": _iso_from_epoch(time.time()),
    }
