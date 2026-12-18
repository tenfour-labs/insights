"""Canonical, order-independent, idempotent decoder for Teamup runs and board.sqlite databases.

Separates four explicit domain records without inferring links from timestamps:
1. Launch (`launches`): one run directory under `.teamup/runs/<launch_name>`.
2. Attempt (`attempts`): one execution attempt inside a launch (preserving timeouts and retries).
3. Provider Session (`provider_sessions`): grouped strictly by observed `(provider, session_id)`.
4. Billing Observation (`billing_observations`): deduplicated across `events.jsonl`, `result.json`,
   and multi-block Claude streaming messages (`message.id` / `request_id`).

Invariants enforced:
- Strictly read-only SQLite access (`?mode=ro&immutable=1` or `?mode=ro`); never mutates boards.
- Never executes stored `findings.proof` shell commands (`proof_mode="inspect_only"`).
- Preserves clickable trace anchors and quoted model reasoning excerpts on board messages (INV-03).
- Preserves 100% untruncated model reasoning traces and verbatim raw opaque blobs (INV-02, INV-06).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import zstandard as zstd

READERS_DIR = Path(__file__).resolve().parent
if str(READERS_DIR) not in sys.path:
    sys.path.insert(0, str(READERS_DIR))

from common import NAMES, ROOT, eid, js, to_ts  # noqa: E402

FIRST_PROOF_ROOT = (
    Path.home()
    / ".gemini"
    / "antigravity-cli"
    / "brain"
    / "00000000-0000-0000-0000-000000000000"
    / "scratch"
    / ".teamup"
)
FIRST_PROOF_LAUNCH_NAMES: tuple[str, ...] = (
    "20261211-123508-8487-codex-crosslabOpenBrief",
    "20261211-123513-8913-claude-crosslabOpenBrief",
    "20261211-124107-13752-claude-crosslabTeamupFollowupBrief",
    "20261211-125028-17704-codex-crosslabCodexResumeBrief",
)
PHASE0_RESCUE_TEAMUP_DIR = Path(ROOT) / "lake" / "raw" / "20261211_phase0Rescue" / "teamup"
ACTIVE_PROJECTS_DIR = Path.home() / "projects" / "active"

SKIP_WALK_DIRS = frozenset(
    {
        "node_modules",
        ".git",
        ".venv",
        "venv",
        "dist",
        "build",
        "target",
        ".next",
        "__pycache__",
        ".cache",
        "DerivedData",
    }
)
OPAQUE_KEYS = ("encrypted_content", "signature", "thought_signature", "data")
TRACE_ANCHOR_REF_RE = re.compile(
    r"^(?:(?P<session>[0-9a-fA-F-]{8,})#(?P<target>[^\s]+)|(?P<path>[^:\s]+):(?P<line>\d+(?:-\d+)?))$"
)
INLINE_ANCHOR_RE = re.compile(r"\b([0-9a-f]{8}(?:-[0-9a-f]{4}){0,4}#[0-9A-Za-z:_-]+)\b")


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _iso_utc(val: Any) -> str | None:
    dt = to_ts(val)
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iter_jsonl(path: Path) -> Iterator[tuple[int, str]]:
    if path.suffix == ".zst" or path.name.endswith(".jsonl.zst"):
        dctx = zstd.ZstdDecompressor()
        with path.open("rb") as raw_fh, dctx.stream_reader(raw_fh) as z_fh:
            text_fh = io.TextIOWrapper(z_fh, encoding="utf-8", errors="replace")
            for idx, line in enumerate(text_fh, 1):
                s = line.rstrip("\r\n")
                if s.strip():
                    yield idx, s
    else:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, 1):
                s = line.rstrip("\r\n")
                if s.strip():
                    yield idx, s


def _normalize_provider(agent: str | None, model: str | None = None) -> str:
    a = (agent or "").strip().lower()
    if a in ("claude", "anthropic", "claude-code", "claudecode"):
        return "claude"
    if a in ("codex", "openai"):
        return "codex"
    if a in ("agy", "antigravity", "gemini", "google"):
        return "antigravity"
    if a in ("hermes",):
        return "hermes"
    if a in ("tf-agent", "local", "tfagent"):
        return "tf-agent"
    m = (model or "").strip().lower()
    if "claude" in m:
        return "claude"
    if "gpt" in m or "codex" in m or "o3" in m or "o4" in m:
        return "codex"
    if "gemini" in m:
        return "antigravity"
    return a or "unknown"


def _extract_opaque_metadata(obj: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if not isinstance(obj, dict):
        return found
    for key in OPAQUE_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val:
            found.append(
                {
                    "field": key,
                    "chars": len(val),
                    "bytes": len(val.encode("utf-8", "surrogatepass")),
                    "sha256": _sha256_bytes(val.encode("utf-8", "surrogatepass")),
                }
            )
    return found


def _extract_trace_anchors_and_excerpts(
    body: str,
    raw_refs: Any,
    extra_anchors: Any = None,
    extra_excerpt: Any = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract clickable trace anchors and quoted model reasoning excerpts without dropping raw data."""
    anchors: list[dict[str, Any]] = []
    excerpts: list[str] = []
    seen_anchors: set[str] = set()
    seen_excerpts: set[str] = set()

    def add_excerpt(text: str | None) -> None:
        if not isinstance(text, str):
            return
        cleaned = text.strip()
        if cleaned and cleaned not in seen_excerpts:
            seen_excerpts.add(cleaned)
            excerpts.append(cleaned)

    def add_anchor(anchor: dict[str, Any]) -> None:
        key = json.dumps(anchor, sort_keys=True, ensure_ascii=False)
        if key not in seen_anchors:
            seen_anchors.add(key)
            anchors.append(anchor)

    def ingest_items(val: Any) -> None:
        parsed = val
        if isinstance(val, str) and val.strip():
            try:
                parsed = json.loads(val)
            except json.JSONDecodeError:
                parsed = [val.strip()]
        if isinstance(parsed, dict):
            parsed = [parsed]
        if not isinstance(parsed, list):
            return
        for item in parsed:
            if isinstance(item, dict):
                anchor_obj: dict[str, Any] = {
                    "type": str(item.get("type") or "trace_anchor"),
                    "anchor_id": item.get("anchor_id") or item.get("anchorId"),
                    "launch_id": item.get("launch_id") or item.get("launchId"),
                    "provider": item.get("provider"),
                    "session_id": item.get("session_id") or item.get("sessionId") or item.get("provider_session_id"),
                    "event_id": item.get("event_id") or item.get("eventId"),
                    "event_seq": item.get("event_seq") if item.get("event_seq") is not None else item.get("eventSeq"),
                    "byte_offset": item.get("byte_offset") if item.get("byte_offset") is not None else item.get("byteOffset"),
                    "locator": item.get("locator") or item.get("raw_locator") or item.get("anchor") or item.get("ref"),
                    "label": item.get("label") or item.get("title"),
                }
                excerpt = item.get("excerpt") or item.get("quoted_excerpt") or item.get("reasoning_excerpt")
                if isinstance(excerpt, str) and excerpt.strip():
                    anchor_obj["excerpt"] = excerpt.strip()
                    add_excerpt(excerpt)
                add_anchor({k: v for k, v in anchor_obj.items() if v is not None})
            elif isinstance(item, str) and item.strip():
                s = item.strip()
                m = TRACE_ANCHOR_REF_RE.match(s)
                if m and m.group("session"):
                    add_anchor(
                        {
                            "type": "trace_anchor",
                            "session_id": m.group("session"),
                            "locator": m.group("target"),
                            "ref": s,
                        }
                    )
                elif m and m.group("path"):
                    add_anchor(
                        {
                            "type": "file_ref",
                            "path": m.group("path"),
                            "line": m.group("line"),
                            "ref": s,
                        }
                    )
                else:
                    add_anchor({"type": "ref", "ref": s})

    ingest_items(raw_refs)
    ingest_items(extra_anchors)
    if isinstance(extra_excerpt, str):
        add_excerpt(extra_excerpt)

    # Extract inline session#locator trace anchors mentioned in message body
    for m in INLINE_ANCHOR_RE.finditer(body or ""):
        token = m.group(1)
        sess, loc = token.split("#", 1)
        add_anchor(
            {
                "type": "trace_anchor",
                "session_id": sess,
                "locator": loc,
                "ref": token,
            }
        )

    # Extract Markdown blockquote reasoning excerpts from message body
    quote_buf: list[str] = []
    for line in (body or "").splitlines():
        if line.lstrip().startswith(">"):
            quote_buf.append(line.lstrip()[1:].strip())
        elif quote_buf:
            add_excerpt("\n".join(quote_buf))
            quote_buf = []
    if quote_buf:
        add_excerpt("\n".join(quote_buf))

    return anchors, excerpts


def _is_readonly_without_wal(path: Path) -> bool:
    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    writable = bool(mode & 0o222)
    wal_exists = Path(f"{path}-wal").exists()
    return (not writable) and (not wal_exists)


def _open_sqlite_readonly(path: Path) -> sqlite3.Connection:
    """Safely read a SQLite board without locking writers or reading stale pages from WAL.

    Read-only archived snapshots (chmod 0444 without -wal) open with immutable=1.
    Live or writable boards are copied into an isolated :memory: DB via Connection.backup().
    """
    if _is_readonly_without_wal(path):
        try:
            return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        except sqlite3.OperationalError:
            pass
    try:
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.OperationalError:
        return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    mem = sqlite3.connect(":memory:")
    try:
        src.backup(mem)
    finally:
        src.close()
    return mem


_CODEX_ROLLOUT_INDEX_CACHE: dict[str, Path | None] = {}


def _find_codex_rollout_path(session_id: str) -> Path | None:
    if not session_id or len(session_id) < 8:
        return None
    if session_id in _CODEX_ROLLOUT_INDEX_CACHE:
        return _CODEX_ROLLOUT_INDEX_CACHE[session_id]
    home = Path.home()
    roots = [
        home / ".codex" / "sessions",
        home / "data" / "aiCorpus" / "lake" / "raw" / "20261211_phase0Rescue" / "codex" / "sessions",
    ]
    pat = f"*{session_id}.jsonl"
    found: Path | None = None
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for cand in root.rglob(pat):
                if cand.is_file():
                    found = cand
                    break
        except OSError:
            continue
        if found is not None:
            break
    _CODEX_ROLLOUT_INDEX_CACHE[session_id] = found
    return found


def _enrich_codex_rollout_timestamps(provider_session_id: str | None, events_out: list[dict[str, Any]]) -> None:
    """Attach real millisecond timestamps from matching Codex rollout JSONL onto untimed stdout lines."""
    if not provider_session_id or not events_out:
        return
    if not any(ev.get("ts_source") == "inferred_launch_start" for ev in events_out):
        return
    rollout = _find_codex_rollout_path(provider_session_id)
    if rollout is None:
        return

    by_bucket: dict[str, list[str]] = {
        "thread.started": [],
        "turn.started": [],
        "thinking": [],
        "message": [],
        "tool_call": [],
        "tool_result": [],
        "turn.completed": [],
    }
    try:
        for _, raw in _iter_jsonl(rollout):
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            ts = _iso_utc(obj.get("timestamp"))
            if not ts:
                continue
            etype = str(obj.get("type") or "")
            pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if etype == "session_meta":
                by_bucket["thread.started"].append(ts)
            elif etype == "turn_context":
                by_bucket["turn.started"].append(ts)
            elif etype == "response_item":
                pt = str(pl.get("type") or "")
                if pt == "reasoning":
                    by_bucket["thinking"].append(ts)
                elif pt == "message" and str(pl.get("role") or "") == "assistant":
                    by_bucket["message"].append(ts)
                elif pt in ("function_call", "custom_tool_call"):
                    by_bucket["tool_call"].append(ts)
                elif pt in ("function_call_output", "custom_tool_call_output"):
                    by_bucket["tool_result"].append(ts)
            elif etype == "event_msg" and str(pl.get("type") or "") == "task_complete":
                by_bucket["turn.completed"].append(ts)
    except OSError:
        return

    cursors: dict[str, int] = {k: 0 for k in by_bucket}
    for ev in events_out:
        if ev.get("ts_source") != "inferred_launch_start":
            continue
        sf = ev.get("source_flags") or {}
        et = str(sf.get("event_type") or "")
        key: str | None = None
        if et in ("thread.started", "turn.started", "turn.completed"):
            key = et
        elif ev.get("kind") in ("thinking", "tool_call", "tool_result"):
            key = str(ev["kind"])
        elif ev.get("kind") == "message" and ev.get("role") == "assistant":
            key = "message"
        if key and cursors[key] < len(by_bucket[key]):
            ev["ts_utc"] = by_bucket[key][cursors[key]]
            ev["ts_source"] = "rollout"
            cursors[key] += 1


def canonical_teamup_event_id(
    launch_name: str,
    line_no: int,
    block_index: int = 0,
    *,
    events_filename: str = "events.jsonl",
    attempt_index: int = 1,
) -> str:
    """Path-independent, kind-independent canonical occurrence ID shared by live and batch decoders.

    First-attempt files (`events.jsonl*`, attempt_index=1) retain the exact historical 3-tuple ID
    for parity; retry attempts (`events-retry.jsonl*` or attempt_index > 1) carry the attempt tag
    so corresponding line numbers never collide across attempts.
    """
    is_retry = int(attempt_index) > 1 or str(events_filename or "").startswith("events-retry")
    if not is_retry:
        return eid("teamup_occ", str(launch_name), int(line_no), int(block_index))
    return eid("teamup_occ", str(launch_name), f"a{max(2, int(attempt_index))}", int(line_no), int(block_index))


def decode_run_event_object(
    obj: Any,
    *,
    launch_name: str,
    line_no: int,
    raw_line: str = "",
    events_filename: str = "events.jsonl",
    launch_id: str | None = None,
    attempt_id: str | None = None,
    attempt_index: int = 1,
    provider: str = "unknown",
    provider_session_id: str | None = None,
    model: str | None = None,
    started_utc: str | None = None,
    parse_error: str | None = None,
) -> list[dict[str, Any]]:
    """Canonical per-line event decoder shared verbatim by Teamup batch replay and LiveRunTailer."""
    lid = launch_id or eid("teamup_launch", launch_name)
    aid = attempt_id or eid("teamup_attempt", launch_name, attempt_index)
    locator = f"{launch_name}/{events_filename}#L{line_no}"
    out: list[dict[str, Any]] = []

    def emit(
        *,
        block_index: int,
        role: str,
        kind: str,
        text: str,
        content_json: Any,
        ts_val: Any = None,
        native_id: str | None = None,
        ev_model: str | None = None,
        source_flags: dict[str, Any] | None = None,
    ) -> None:
        opaque_fields = _extract_opaque_metadata(content_json)
        ev_raw_ts = _iso_utc(ts_val)
        ts_source = "event" if ev_raw_ts else "inferred_launch_start"
        out.append(
            {
                "event_id": canonical_teamup_event_id(
                    launch_name,
                    line_no,
                    block_index,
                    events_filename=events_filename,
                    attempt_index=attempt_index,
                ),
                "launch_id": lid,
                "launch_name": launch_name,
                "attempt_id": aid,
                "attempt_index": attempt_index,
                "provider": provider,
                "provider_session_id": provider_session_id,
                "model": ev_model or model,
                "line_no": line_no,
                "block_index": block_index,
                "ts_utc": ev_raw_ts or started_utc,
                "ts_source": ts_source,
                "native_id": native_id,
                "role": role,
                "kind": kind,
                "text": text,
                "content_json": content_json,
                "opaque_fields": opaque_fields,
                "locator": locator,
                "source_flags": source_flags or {},
            }
        )

    if parse_error is not None:
        emit(
            block_index=0,
            role="meta",
            kind="meta",
            text=raw_line,
            content_json={"parse_error": parse_error, "raw_line": raw_line},
            source_flags={"type": "parse_error"},
        )
        return out

    if not isinstance(obj, dict):
        emit(
            block_index=0,
            role="meta",
            kind="meta",
            text=raw_line,
            content_json={"raw_value": obj},
            source_flags={"type": "non_dict"},
        )
        return out

    etype = str(obj.get("type") or "")
    ts_val = obj.get("timestamp") or obj.get("ts") or obj.get("ts_utc") or obj.get("created_at")

    # 1. Codex item.started / item.completed
    if etype in ("item.started", "item.completed") and isinstance(obj.get("item"), dict):
        it = obj["item"]
        it_type = str(it.get("type") or "")
        it_id = str(it.get("id") or f"L{line_no}")
        if it_type == "reasoning":
            rtext = it.get("text") if isinstance(it.get("text"), str) else ""
            emit(
                block_index=0,
                role="assistant",
                kind="thinking",
                text=rtext,
                content_json=it,
                ts_val=ts_val,
                native_id=it_id,
                source_flags={"event_type": etype, "item_type": it_type},
            )
        elif it_type == "agent_message":
            mtext = it.get("text") if isinstance(it.get("text"), str) else ""
            emit(
                block_index=0,
                role="assistant",
                kind="message",
                text=mtext,
                content_json=it,
                ts_val=ts_val,
                native_id=it_id,
                source_flags={"event_type": etype, "item_type": it_type},
            )
        elif it_type in ("command_execution", "web_search", "file_change", "mcp_tool_call"):
            tname = "Bash" if it_type == "command_execution" else it_type
            cmd = it.get("command") or it.get("query") or it.get("tool") or ""
            out_txt = it.get("aggregated_output") or it.get("output") or ""
            kind_val = "tool_call" if etype == "item.started" else "tool_result"
            role_val = "assistant" if kind_val == "tool_call" else "tool"
            body_txt = (
                f"{tname}\n{cmd}"
                if kind_val == "tool_call"
                else (str(out_txt) if out_txt else f"{tname}\n{cmd}")
            )
            emit(
                block_index=0,
                role=role_val,
                kind=kind_val,
                text=body_txt,
                content_json=it,
                ts_val=ts_val,
                native_id=it_id,
                source_flags={
                    "event_type": etype,
                    "item_type": it_type,
                    "tool": tname,
                    "exit_code": it.get("exit_code"),
                    "status": it.get("status"),
                },
            )
        else:
            emit(
                block_index=0,
                role="meta",
                kind="meta",
                text=str(it.get("message") or it.get("text") or ""),
                content_json=obj,
                ts_val=ts_val,
                native_id=it_id,
                source_flags={"event_type": etype, "item_type": it_type},
            )
        return out

    # 2. Codex turn.completed
    if etype == "turn.completed":
        emit(
            block_index=0,
            role="meta",
            kind="meta",
            text="",
            content_json=obj,
            ts_val=ts_val,
            native_id=f"turn_completed:{line_no}",
            source_flags={"event_type": etype},
        )
        return out

    # 3. Claude final result event
    if etype == "result":
        res_text = obj.get("result") if isinstance(obj.get("result"), str) else ""
        ev_model = model
        cum_model = _extract_model_usage_cumulative(obj.get("modelUsage") or {})
        if not ev_model and cum_model and cum_model.get("models"):
            ev_model = cum_model["models"][0]
        emit(
            block_index=0,
            role="assistant",
            kind="message" if res_text else "meta",
            text=res_text,
            content_json=obj,
            ts_val=ts_val,
            native_id=f"result:{attempt_index}:{line_no}",
            ev_model=ev_model,
            source_flags={
                "event_type": "result",
                "subtype": obj.get("subtype"),
                "is_error": bool(obj.get("is_error", False)),
                "num_turns": obj.get("num_turns"),
            },
        )
        return out

    # 4. Claude streaming assistant message (one event per content block)
    if etype == "assistant" and isinstance(obj.get("message"), dict):
        msg = obj["message"]
        msg_model = str(msg.get("model") or model or "") or None
        msg_id = str(msg.get("id") or obj.get("request_id") or obj.get("uuid") or f"L{line_no}")
        content = msg.get("content")
        blocks = (
            content
            if isinstance(content, list)
            else ([{"type": "text", "text": content}] if isinstance(content, str) else [])
        )
        for bi, blk in enumerate(blocks):
            if not isinstance(blk, dict):
                continue
            bt = str(blk.get("type") or "")
            if bt in ("thinking", "redacted_thinking"):
                t_txt = blk.get("thinking") if isinstance(blk.get("thinking"), str) else ""
                emit(
                    block_index=bi,
                    role="assistant",
                    kind="thinking",
                    text=t_txt,
                    content_json=blk,
                    ts_val=ts_val,
                    native_id=f"{msg_id}:b{bi}",
                    ev_model=msg_model,
                    source_flags={"event_type": "assistant", "block_type": bt, "message_id": msg_id},
                )
            elif bt == "text":
                emit(
                    block_index=bi,
                    role="assistant",
                    kind="message",
                    text=blk.get("text") if isinstance(blk.get("text"), str) else "",
                    content_json=blk,
                    ts_val=ts_val,
                    native_id=f"{msg_id}:b{bi}",
                    ev_model=msg_model,
                    source_flags={"event_type": "assistant", "block_type": bt, "message_id": msg_id},
                )
            elif bt in ("tool_use", "server_tool_use", "mcp_tool_use"):
                tname = str(blk.get("name") or "tool")
                emit(
                    block_index=bi,
                    role="assistant",
                    kind="tool_call",
                    text=f"{tname}\n{json.dumps(blk.get('input'), ensure_ascii=False, sort_keys=True)}",
                    content_json=blk,
                    ts_val=ts_val,
                    native_id=str(blk.get("id") or f"{msg_id}:b{bi}"),
                    ev_model=msg_model,
                    source_flags={"event_type": "assistant", "block_type": bt, "tool": tname, "message_id": msg_id},
                )
            else:
                emit(
                    block_index=bi,
                    role="meta",
                    kind="meta",
                    text="",
                    content_json=blk,
                    ts_val=ts_val,
                    native_id=f"{msg_id}:b{bi}",
                    ev_model=msg_model,
                    source_flags={"event_type": "assistant", "block_type": bt, "message_id": msg_id},
                )
        return out

    # 5. Claude user / tool_result event (one event per content block)
    if etype == "user" and isinstance(obj.get("message"), dict):
        msg = obj["message"]
        content = msg.get("content")
        blocks = (
            content
            if isinstance(content, list)
            else ([{"type": "text", "text": content}] if isinstance(content, str) else [])
        )
        for bi, blk in enumerate(blocks):
            if not isinstance(blk, dict):
                continue
            bt = str(blk.get("type") or "")
            if bt == "tool_result":
                c_val = blk.get("content")
                txt_out = c_val if isinstance(c_val, str) else json.dumps(c_val, ensure_ascii=False)
                emit(
                    block_index=bi,
                    role="tool",
                    kind="tool_result",
                    text=txt_out,
                    content_json=blk,
                    ts_val=ts_val,
                    native_id=str(blk.get("tool_use_id") or f"L{line_no}:b{bi}"),
                    source_flags={
                        "event_type": "user",
                        "block_type": bt,
                        "is_error": bool(blk.get("is_error", False)),
                    },
                )
            else:
                emit(
                    block_index=bi,
                    role="user",
                    kind="message",
                    text=blk.get("text") if isinstance(blk.get("text"), str) else "",
                    content_json=blk,
                    ts_val=ts_val,
                    native_id=f"L{line_no}:b{bi}",
                    source_flags={"event_type": "user", "block_type": bt},
                )
        return out

    # 6. Claude Tier-2 stream_event / content_block_delta partial deltas
    if etype in ("stream_event", "content_block_delta"):
        ev_inner = obj.get("event") if isinstance(obj.get("event"), dict) else obj
        delta = ev_inner.get("delta") if isinstance(ev_inner.get("delta"), dict) else {}
        dtype = str(delta.get("type") or "")
        if dtype in ("thinking_delta", "signature_delta"):
            emit(
                block_index=int(ev_inner.get("index") or 0),
                role="assistant",
                kind="thinking",
                text=delta.get("thinking") if isinstance(delta.get("thinking"), str) else "",
                content_json=obj,
                ts_val=ts_val,
                native_id=f"delta:{line_no}",
                source_flags={"event_type": etype, "delta_type": dtype, "partial_delta": True},
            )
        else:
            emit(
                block_index=0,
                role="meta",
                kind="meta",
                text=delta.get("text") if isinstance(delta.get("text"), str) else "",
                content_json=obj,
                ts_val=ts_val,
                native_id=f"delta:{line_no}",
                source_flags={"event_type": etype, "delta_type": dtype, "partial_delta": True},
            )
        return out

    # 7. OpenAI Responses reasoning deltas if ever mirrored directly into events.jsonl
    if etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
        txt = obj.get("delta") if isinstance(obj.get("delta"), str) else ""
        emit(
            block_index=0,
            role="assistant",
            kind="thinking",
            text=txt,
            content_json=obj,
            ts_val=ts_val,
            native_id=f"oai_delta:{line_no}",
            source_flags={"event_type": etype, "partial_delta": True},
        )
        return out

    # 8. Antigravity single-JSON response format ({conversation_id, status, response})
    if not etype and ("response" in obj or "conversation_id" in obj):
        resp_txt = obj.get("response") if isinstance(obj.get("response"), str) else ""
        emit(
            block_index=0,
            role="assistant",
            kind="message" if resp_txt else "meta",
            text=resp_txt,
            content_json=obj,
            ts_val=ts_val,
            native_id=str(obj.get("conversation_id") or f"L{line_no}"),
            source_flags={"event_type": "agy_response", "status": obj.get("status")},
        )
        return out

    # 8b. Local Studio checkpoint response (preserves verbatim reasoning + content, INV-01/INV-04)
    if etype == "local_checkpoint_response":
        bidx = 0
        reasoning_txt = obj.get("reasoning") if isinstance(obj.get("reasoning"), str) else ""
        if reasoning_txt:
            emit(
                block_index=bidx,
                role="assistant",
                kind="thinking",
                text=reasoning_txt,
                content_json={"type": "thinking", "thinking": reasoning_txt, "checkpoint_id": obj.get("checkpoint_id")},
                ts_val=ts_val,
                model_val=str(obj.get("model") or model or "") or None,
                native_id=f"local_think:{line_no}",
                source_flags={"event_type": etype, "checkpoint_id": obj.get("checkpoint_id"), "overflow": bool(obj.get("overflow"))},
            )
            bidx += 1
        content_txt = obj.get("content") if isinstance(obj.get("content"), str) else ""
        emit(
            block_index=bidx,
            role="assistant",
            kind="message" if content_txt else "meta",
            text=content_txt,
            content_json=obj,
            ts_val=ts_val,
            model_val=str(obj.get("model") or model or "") or None,
            native_id=f"local_resp:{line_no}",
            source_flags={"event_type": etype, "checkpoint_id": obj.get("checkpoint_id"), "overflow": bool(obj.get("overflow"))},
        )
        return out

    # 9. Preserved metadata / lifecycle / error records
    err_msg = obj.get("message") if isinstance(obj.get("message"), str) else ""
    emit(
        block_index=0,
        role="system" if etype == "error" else "meta",
        kind="meta",
        text=err_msg,
        content_json=obj,
        ts_val=ts_val,
        native_id=f"{etype or 'rec'}:{line_no}",
        source_flags={"event_type": etype or "unknown"},
    )
    return out


def decode_board_sqlite(board_path: str | Path) -> dict[str, Any]:
    """Decode one `.teamup/board.sqlite` database strictly read-only.

    Never mutates tables and never executes stored finding proof commands.
    """
    bpath = Path(board_path)
    if not bpath.is_file():
        return {
            "board_path": str(bpath),
            "exists": False,
            "board_sha256": None,
            "tables": [],
            "agents": [],
            "messages": [],
            "findings": [],
            "rounds": [],
            "cursors": [],
            "trace_anchors": [],
            "team_runs": [],
            "team_participants": [],
            "interventions": [],
            "visit_cursors": [],
            "stats": {
                "agent_count": 0,
                "message_count": 0,
                "finding_count": 0,
                "verified_finding_count": 0,
                "open_finding_count": 0,
                "round_count": 0,
                "trace_anchor_count": 0,
                "quoted_excerpt_count": 0,
            },
        }

    con = _open_sqlite_readonly(bpath)
    con.row_factory = sqlite3.Row
    try:
        tables = sorted(
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        tset = set(tables)

        agents: list[dict[str, Any]] = []
        if "agents" in tset:
            for r in con.execute("SELECT * FROM agents ORDER BY registered_ts ASC, name ASC").fetchall():
                d = dict(r)
                meta_raw = d.get("meta")
                if isinstance(meta_raw, str):
                    try:
                        d["meta_parsed"] = json.loads(meta_raw)
                    except json.JSONDecodeError:
                        d["meta_parsed"] = {}
                agents.append(d)

        trace_anchors_rows: list[dict[str, Any]] = []
        anchors_by_msg: dict[int, list[dict[str, Any]]] = {}
        if "trace_anchors" in tset:
            for r in con.execute(
                "SELECT * FROM trace_anchors ORDER BY created_at ASC, anchor_id ASC"
            ).fetchall():
                ad = dict(r)
                ad["created_at_utc"] = _iso_utc(ad.get("created_at"))
                trace_anchors_rows.append(ad)
                mid_val = ad.get("message_id")
                if mid_val is not None:
                    anchors_by_msg.setdefault(int(mid_val), []).append(
                        {
                            "type": "trace_anchor",
                            "anchor_id": ad.get("anchor_id"),
                            "launch_id": ad.get("launch_id"),
                            "provider": ad.get("provider"),
                            "session_id": ad.get("provider_session_id"),
                            "event_seq": ad.get("event_seq"),
                            "byte_offset": ad.get("byte_offset"),
                            "locator": ad.get("raw_locator"),
                            "excerpt": ad.get("quoted_excerpt"),
                        }
                    )

        messages: list[dict[str, Any]] = []
        total_anchors = 0
        total_excerpts = 0
        if "messages" in tset:
            for r in con.execute("SELECT * FROM messages ORDER BY id ASC").fetchall():
                d = dict(r)
                body = str(d.get("body") or "")
                db_anchors = anchors_by_msg.get(int(d["id"])) if d.get("id") is not None else None
                anchors, excerpts = _extract_trace_anchors_and_excerpts(
                    body,
                    d.get("refs"),
                    extra_anchors=db_anchors or d.get("trace_anchors") or d.get("trace_anchor_json"),
                    extra_excerpt=d.get("reasoning_excerpt") or d.get("quoted_excerpt"),
                )
                d["ts_utc"] = _iso_utc(d.get("ts"))
                d["trace_anchors"] = anchors
                d["quoted_reasoning_excerpts"] = excerpts
                total_anchors += len(anchors)
                total_excerpts += len(excerpts)
                messages.append(d)

        findings: list[dict[str, Any]] = []
        if "findings" in tset:
            for r in con.execute("SELECT * FROM findings ORDER BY id ASC").fetchall():
                d = dict(r)
                d["created_ts_utc"] = _iso_utc(d.get("created_ts"))
                d["updated_ts_utc"] = _iso_utc(d.get("updated_ts"))
                # Stored proof strings are inspect-only and must never be executed by decoders.
                d["proof_mode"] = "inspect_only"
                d["proof_executable"] = False
                findings.append(d)

        rounds: list[dict[str, Any]] = []
        if "rounds" in tset:
            for r in con.execute("SELECT * FROM rounds ORDER BY id ASC").fetchall():
                d = dict(r)
                d["ts_utc"] = _iso_utc(d.get("ts"))
                rounds.append(d)

        cursors: list[dict[str, Any]] = []
        if "cursors" in tset:
            for r in con.execute("SELECT * FROM cursors ORDER BY name ASC").fetchall():
                cursors.append(dict(r))

        team_runs: list[dict[str, Any]] = []
        if "team_runs" in tset:
            for r in con.execute("SELECT * FROM team_runs ORDER BY created_at DESC, rowid DESC").fetchall():
                team_runs.append(dict(r))

        team_participants: list[dict[str, Any]] = []
        if "team_participants" in tset:
            for r in con.execute("SELECT * FROM team_participants ORDER BY rowid ASC").fetchall():
                team_participants.append(dict(r))

        interventions: list[dict[str, Any]] = []
        if "interventions" in tset:
            stage_map = {
                "saved": "saved",
                "dispatched": "queued",
                "queued_for_next_turn": "queued",
                "accepted_by_turn": "accepted",
                "recorded_in_transcript": "recorded",
                "handled": "handled",
                "observed": "observed",
                "rejected": "rejected",
                "expired": "expired",
                "outcome_unknown": "outcome_unknown",
            }
            for r in con.execute("SELECT * FROM interventions ORDER BY created_at DESC, rowid DESC").fetchall():
                iv = dict(r)
                try:
                    iv["receipt"] = json.loads(iv.get("receipt_json") or "{}")
                except json.JSONDecodeError:
                    iv["receipt"] = {}
                iv["steered"] = bool(iv.get("steered"))
                iv["delivery_stage"] = iv.get("delivery_stage") or stage_map.get(str(iv.get("state") or ""), "saved")
                interventions.append(iv)

        visit_cursors: list[dict[str, Any]] = []
        if "since_last_visit_cursors" in tset:
            for r in con.execute("SELECT * FROM since_last_visit_cursors ORDER BY updated_at DESC").fetchall():
                visit_cursors.append(dict(r))
    finally:
        con.close()

    verified_count = sum(1 for f in findings if f.get("state") == "verified")
    open_count = sum(1 for f in findings if f.get("state") == "open")

    return {
        "board_path": str(bpath),
        "exists": True,
        "board_sha256": _sha256_file(bpath),
        "tables": tables,
        "agents": agents,
        "messages": messages,
        "findings": findings,
        "rounds": rounds,
        "cursors": cursors,
        "trace_anchors": trace_anchors_rows,
        "team_runs": team_runs,
        "team_participants": team_participants,
        "interventions": interventions,
        "visit_cursors": visit_cursors,
        "stats": {
            "agent_count": len(agents),
            "message_count": len(messages),
            "finding_count": len(findings),
            "verified_finding_count": verified_count,
            "open_finding_count": open_count,
            "round_count": len(rounds),
            "trace_anchor_count": max(total_anchors, len(trace_anchors_rows)),
            "quoted_excerpt_count": total_excerpts,
            "intervention_count": len(interventions),
        },
    }


def _find_events_file(run_dir: Path) -> Path | None:
    for name in ("events.jsonl", "events.jsonl.zst"):
        cand = run_dir / name
        if cand.is_file():
            return cand
    return None


def _find_events_files(run_dir: Path) -> list[tuple[int, Path]]:
    """Return ordered (attempt_index, path) pairs covering initial and retry event streams."""
    found: list[tuple[int, Path]] = []
    primary = _find_events_file(run_dir)
    if primary is not None:
        found.append((1, primary))
    for retry_name in ("events-retry.jsonl", "events-retry.jsonl.zst"):
        cand = run_dir / retry_name
        if cand.is_file():
            found.append((2, cand))
            break
    return found


def _extract_claude_usage_fields(usage: dict[str, Any]) -> dict[str, int]:
    thinking_toks = 0
    out_details = usage.get("output_tokens_details")
    if isinstance(out_details, dict) and out_details.get("thinking_tokens") is not None:
        thinking_toks = int(out_details.get("thinking_tokens") or 0)
    elif usage.get("thinking_tokens") is not None:
        thinking_toks = int(usage.get("thinking_tokens") or 0)
    return {
        "input_tokens": int(usage.get("input_tokens") or 0),
        "cache_read_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
        "cache_creation_input_tokens": int(usage.get("cache_creation_input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "thinking_tokens": thinking_toks,
    }


def _extract_model_usage_cumulative(model_usage: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(model_usage, dict) or not model_usage:
        return None
    totals = {
        "input_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "cost_usd": 0.0,
        "models": sorted(model_usage.keys()),
    }
    has_cost = False
    for _, mu in model_usage.items():
        if not isinstance(mu, dict):
            continue
        totals["input_tokens"] += int(mu.get("inputTokens") or 0)
        totals["cache_read_input_tokens"] += int(mu.get("cacheReadInputTokens") or 0)
        totals["cache_creation_input_tokens"] += int(mu.get("cacheCreationInputTokens") or 0)
        totals["output_tokens"] += int(mu.get("outputTokens") or 0)
        totals["thinking_tokens"] += int(mu.get("thinkingTokens") or 0)
        if mu.get("costUSD") is not None:
            totals["cost_usd"] += float(mu["costUSD"])
            has_cost = True
    if not has_cost:
        totals["cost_usd"] = None
    return totals


def decode_teamup_launch(run_dir: str | Path) -> dict[str, Any]:
    """Decode one Teamup launch directory into Launch, Attempt, Provider Session, Billing, and Events.

    All emitted IDs are path-independent and derived strictly from canonical launch name,
    attempt index, line number, and block position so replaying from an isolated restore
    directory produces byte-identical IDs.
    """
    rdir = Path(run_dir)
    launch_name = rdir.name
    launch_id = eid("teamup_launch", launch_name)

    result_path = rdir / "result.json"
    meta_path = rdir / "meta.json"
    decision_path = rdir / "decisionCapture.json"
    prompt_path = rdir / "prompt.md"
    reply_path = rdir / "reply.md"
    events_files = _find_events_files(rdir)
    events_path = events_files[0][1] if events_files else None
    current_events_name = events_path.name if events_path else "events.jsonl"

    result_doc: dict[str, Any] = {}
    if result_path.is_file():
        try:
            parsed = json.loads(result_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(parsed, dict):
                result_doc = parsed
        except (OSError, json.JSONDecodeError):
            result_doc = {}

    meta_doc: dict[str, Any] | None = None
    if meta_path.is_file():
        try:
            parsed_m = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(parsed_m, dict):
                meta_doc = parsed_m
        except (OSError, json.JSONDecodeError):
            meta_doc = None

    decision_capture_doc: dict[str, Any] | None = None
    if decision_path.is_file():
        try:
            parsed_dc = json.loads(decision_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(parsed_dc, dict):
                decision_capture_doc = parsed_dc
        except (OSError, json.JSONDecodeError):
            decision_capture_doc = None

    prompt_text = prompt_path.read_text(encoding="utf-8", errors="replace") if prompt_path.is_file() else None
    reply_text = reply_path.read_text(encoding="utf-8", errors="replace") if reply_path.is_file() else None

    file_digests: dict[str, str] = {}
    digest_targets: list[tuple[str, Path | None]] = [
        ("result.json", result_path),
        ("meta.json", meta_path),
        ("decisionCapture.json", decision_path),
        ("prompt.md", prompt_path),
        ("reply.md", reply_path),
    ]
    for _, ev_fp in events_files:
        digest_targets.append((ev_fp.name, ev_fp))
    for fname, fpath in digest_targets:
        if fpath is not None and fpath.is_file():
            digest = _sha256_file(fpath)
            if digest:
                file_digests[fname] = digest

    agent_raw = str(result_doc.get("agent") or (meta_doc or {}).get("agent") or "").strip()
    model_val = result_doc.get("model") or (meta_doc or {}).get("model")
    if isinstance(model_val, str):
        model_val = model_val.strip() or None
    else:
        model_val = None
    provider = _normalize_provider(agent_raw, model_val)

    provider_session_id: str | None = (
        str(result_doc.get("session_id")).strip()
        if result_doc.get("session_id")
        else None
    )
    started = result_doc.get("started")
    ended = result_doc.get("ended")
    started_utc = _iso_utc(started)
    ended_utc = _iso_utc(ended)
    state = str(result_doc.get("state") or "unknown").strip().lower()
    exit_code = result_doc.get("exit_code")

    events_out: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    billing_observations: list[dict[str, Any]] = []

    raw_event_line_count = 0
    attempt_index = 1
    current_attempt_id = eid("teamup_attempt", launch_name, attempt_index)
    attempt_line_counts: dict[int, int] = {1: 0}
    attempt_states: dict[int, str] = {1: state}
    attempt_started_ts: dict[int, str | None] = {1: started_utc}
    attempt_ended_ts: dict[int, str | None] = {1: ended_utc}

    # Deduplicate Claude streaming assistant usage across content blocks sharing message.id / request_id
    claude_msg_usage_by_key: dict[str, dict[str, Any]] = {}
    launch_result_billing: dict[str, Any] | None = None
    deduped_duplicate_reports = 0
    seen_thread_starts = 0
    seen_claude_results = 0

    seq = 0
    thinking_count = 0
    thinking_chars = 0
    opaque_block_count = 0
    tool_event_count = 0

    def push_event(
        *,
        line_no: int,
        block_index: int,
        role: str,
        kind: str,
        text: str,
        content_json: Any,
        ts_val: Any = None,
        native_id: str | None = None,
        ev_model: str | None = None,
        source_flags: dict[str, Any] | None = None,
    ) -> None:
        nonlocal seq, thinking_count, thinking_chars, opaque_block_count, tool_event_count
        seq += 1
        opaque_fields = _extract_opaque_metadata(content_json)
        if kind == "thinking":
            thinking_count += 1
            thinking_chars += len(text or "")
            if opaque_fields:
                opaque_block_count += 1
        elif kind in ("tool_call", "tool_result"):
            tool_event_count += 1

        ev_id = canonical_teamup_event_id(
            launch_name,
            line_no,
            block_index,
            events_filename=current_events_name,
            attempt_index=attempt_index,
        )
        ev_raw_ts = _iso_utc(ts_val)
        ev_ts = ev_raw_ts or started_utc
        ts_source = "event" if ev_raw_ts else "inferred_launch_start"
        events_out.append(
            {
                "event_id": ev_id,
                "launch_id": launch_id,
                "launch_name": launch_name,
                "attempt_id": current_attempt_id,
                "attempt_index": attempt_index,
                "provider": provider,
                "provider_session_id": provider_session_id,
                "model": ev_model or model_val,
                "seq": seq,
                "line_no": line_no,
                "block_index": block_index,
                "ts_utc": ev_ts,
                "ts_source": ts_source,
                "native_id": native_id,
                "role": role,
                "kind": kind,
                "text": text,
                "content_json": content_json,
                "opaque_fields": opaque_fields,
                "locator": f"{launch_name}/{current_events_name}#L{line_no}",
                "source_flags": source_flags or {},
            }
        )

    for file_attempt_idx, ev_file in events_files:
        if not ev_file.is_file():
            continue
        current_events_name = ev_file.name
        if file_attempt_idx > 1:
            attempt_index = max(attempt_index + 1, file_attempt_idx)
            current_attempt_id = eid("teamup_attempt", launch_name, attempt_index)
            attempt_line_counts.setdefault(attempt_index, 0)
            attempt_states[attempt_index] = state
            attempt_started_ts[attempt_index] = started_utc
            attempt_ended_ts[attempt_index] = ended_utc
            seen_thread_starts = 0
            seen_claude_results = 0
        for line_no, raw_line in _iter_jsonl(ev_file):
            raw_event_line_count += 1
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError as exc:
                attempt_line_counts[attempt_index] = attempt_line_counts.get(attempt_index, 0) + 1
                push_event(
                    line_no=line_no,
                    block_index=0,
                    role="meta",
                    kind="meta",
                    text=raw_line,
                    content_json={"parse_error": str(exc), "raw_line": raw_line},
                    source_flags={"type": "parse_error"},
                )
                continue

            if not isinstance(obj, dict):
                attempt_line_counts[attempt_index] = attempt_line_counts.get(attempt_index, 0) + 1
                push_event(
                    line_no=line_no,
                    block_index=0,
                    role="meta",
                    kind="meta",
                    text=raw_line,
                    content_json={"raw_value": obj},
                    source_flags={"type": "non_dict"},
                )
                continue

            etype = str(obj.get("type") or "")
            ts_val = obj.get("timestamp") or obj.get("ts") or obj.get("created_at")

            # Detect multi-attempt restart inside one launch directory
            if etype == "thread.started":
                seen_thread_starts += 1
                if seen_thread_starts > 1:
                    attempt_index += 1
                    current_attempt_id = eid("teamup_attempt", launch_name, attempt_index)
                    attempt_line_counts[attempt_index] = 0
                    attempt_states[attempt_index] = state
                    attempt_started_ts[attempt_index] = _iso_utc(ts_val) or started_utc
                    attempt_ended_ts[attempt_index] = ended_utc
                tid = obj.get("thread_id")
                if isinstance(tid, str) and tid.strip() and not provider_session_id:
                    provider_session_id = tid.strip()
            elif etype == "result":
                seen_claude_results += 1
                if seen_claude_results > 1:
                    attempt_index += 1
                    current_attempt_id = eid("teamup_attempt", launch_name, attempt_index)
                    attempt_line_counts[attempt_index] = 0
                    attempt_states[attempt_index] = "error" if obj.get("is_error") else "done"
                    attempt_started_ts[attempt_index] = _iso_utc(ts_val) or started_utc
                    attempt_ended_ts[attempt_index] = ended_utc
                sid = obj.get("session_id")
                if isinstance(sid, str) and sid.strip() and not provider_session_id:
                    provider_session_id = sid.strip()
            elif obj.get("conversation_id") and not provider_session_id:
                cid = str(obj["conversation_id"]).strip()
                if cid:
                    provider_session_id = cid

            attempt_line_counts[attempt_index] = attempt_line_counts.get(attempt_index, 0) + 1

            # 1. Codex item.started / item.completed
            if etype in ("item.started", "item.completed") and isinstance(obj.get("item"), dict):
                it = obj["item"]
                it_type = str(it.get("type") or "")
                it_id = str(it.get("id") or f"L{line_no}")

                if it_type == "reasoning":
                    rtext = it.get("text") if isinstance(it.get("text"), str) else ""
                    push_event(
                        line_no=line_no,
                        block_index=0,
                        role="assistant",
                        kind="thinking",
                        text=rtext,
                        content_json=it,
                        ts_val=ts_val,
                        native_id=it_id,
                        source_flags={"event_type": etype, "item_type": it_type},
                    )
                elif it_type == "agent_message":
                    mtext = it.get("text") if isinstance(it.get("text"), str) else ""
                    push_event(
                        line_no=line_no,
                        block_index=0,
                        role="assistant",
                        kind="message",
                        text=mtext,
                        content_json=it,
                        ts_val=ts_val,
                        native_id=it_id,
                        source_flags={"event_type": etype, "item_type": it_type},
                    )
                elif it_type in ("command_execution", "web_search", "file_change", "mcp_tool_call"):
                    tname = "Bash" if it_type == "command_execution" else it_type
                    cmd = it.get("command") or it.get("query") or it.get("tool") or ""
                    out_txt = it.get("aggregated_output") or it.get("output") or ""
                    kind_val = "tool_call" if etype == "item.started" else "tool_result"
                    role_val = "assistant" if kind_val == "tool_call" else "tool"
                    body_txt = f"{tname}\n{cmd}" if kind_val == "tool_call" else (str(out_txt) if out_txt else f"{tname}\n{cmd}")
                    push_event(
                        line_no=line_no,
                        block_index=0,
                        role=role_val,
                        kind=kind_val,
                        text=body_txt,
                        content_json=it,
                        ts_val=ts_val,
                        native_id=it_id,
                        source_flags={
                            "event_type": etype,
                            "item_type": it_type,
                            "tool": tname,
                            "exit_code": it.get("exit_code"),
                            "status": it.get("status"),
                        },
                    )
                else:
                    push_event(
                        line_no=line_no,
                        block_index=0,
                        role="meta",
                        kind="meta",
                        text=str(it.get("message") or it.get("text") or ""),
                        content_json=obj,
                        ts_val=ts_val,
                        native_id=it_id,
                        source_flags={"event_type": etype, "item_type": it_type},
                    )
                continue

            # 2. Codex turn.completed (billing observation with unknown USD cost)
            if etype == "turn.completed":
                usage_raw = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                if usage_raw:
                    b_id = eid("teamup_billing", launch_name, attempt_index, "codex_turn", line_no)
                    billing_observations.append(
                        {
                            "billing_id": b_id,
                            "launch_id": launch_id,
                            "launch_name": launch_name,
                            "attempt_id": current_attempt_id,
                            "provider": provider,
                            "provider_session_id": provider_session_id,
                            "model": model_val,
                            "scope": "turn_completed",
                            "cost_scope": "unknown",
                            "cost_status": "unknown",
                            "cost_usd": None,
                            "input_tokens": int(usage_raw.get("input_tokens") or 0),
                            "cache_read_input_tokens": int(usage_raw.get("cached_input_tokens") or 0),
                            "cache_creation_input_tokens": int(usage_raw.get("cache_write_input_tokens") or 0),
                            "output_tokens": int(usage_raw.get("output_tokens") or 0),
                            "thinking_tokens": int(usage_raw.get("reasoning_output_tokens") or 0),
                            "observed_in": [f"{current_events_name}#L{line_no}"],
                            "deduped_duplicate_reports": 0,
                            "included_in_launch_total": True,
                        }
                    )
                push_event(
                    line_no=line_no,
                    block_index=0,
                    role="meta",
                    kind="meta",
                    text="",
                    content_json=obj,
                    ts_val=ts_val,
                    native_id=f"turn_completed:{line_no}",
                    source_flags={"event_type": etype},
                )
                continue

            # 3. Claude final result event (usage + total_cost_usd)
            if etype == "result":
                res_text = obj.get("result") if isinstance(obj.get("result"), str) else ""
                usage_dict = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                inc = _extract_claude_usage_fields(usage_dict)
                cum_model = _extract_model_usage_cumulative(obj.get("modelUsage") or {})
                raw_cost = obj.get("total_cost_usd")
                cost_usd = float(raw_cost) if raw_cost is not None else None
                ev_model = model_val
                if not ev_model and cum_model and cum_model.get("models"):
                    ev_model = cum_model["models"][0]
                    model_val = ev_model

                # Detect whether modelUsage / costUSD represents a resumed session cumulative total
                cost_scope = "launch_reported" if cost_usd is not None else "unknown"
                if cum_model is not None:
                    if (
                        cum_model["input_tokens"] > inc["input_tokens"]
                        or cum_model["output_tokens"] > inc["output_tokens"]
                        or cum_model["cache_read_input_tokens"] > inc["cache_read_input_tokens"]
                    ):
                        cost_scope = "session_cumulative_reported"

                b_id = eid("teamup_billing", launch_name, attempt_index, "launch_result", provider_session_id or "")
                launch_result_billing = {
                    "billing_id": b_id,
                    "launch_id": launch_id,
                    "launch_name": launch_name,
                    "attempt_id": current_attempt_id,
                    "provider": provider,
                    "provider_session_id": provider_session_id,
                    "model": ev_model,
                    "scope": "launch_result",
                    "cost_scope": cost_scope,
                    "cost_status": "reported" if cost_usd is not None else "unknown",
                    "cost_usd": cost_usd,
                    "input_tokens": inc["input_tokens"],
                    "cache_read_input_tokens": inc["cache_read_input_tokens"],
                    "cache_creation_input_tokens": inc["cache_creation_input_tokens"],
                    "output_tokens": inc["output_tokens"],
                    "thinking_tokens": inc["thinking_tokens"],
                    "cumulative_session_usage": cum_model,
                    "duration_ms": obj.get("duration_ms"),
                    "num_turns": obj.get("num_turns"),
                    "observed_in": [f"{current_events_name}#L{line_no}"],
                    "deduped_duplicate_reports": 0,
                    "included_in_launch_total": True,
                }
                billing_observations.append(launch_result_billing)

                push_event(
                    line_no=line_no,
                    block_index=0,
                    role="assistant",
                    kind="message" if res_text else "meta",
                    text=res_text,
                    content_json=obj,
                    ts_val=ts_val,
                    native_id=f"result:{attempt_index}:{line_no}",
                    ev_model=ev_model,
                    source_flags={
                        "event_type": "result",
                        "subtype": obj.get("subtype"),
                        "is_error": bool(obj.get("is_error", False)),
                        "num_turns": obj.get("num_turns"),
                    },
                )
                continue

            # 4. Claude streaming assistant message (dedupe usage by message.id / request_id!)
            if etype == "assistant" and isinstance(obj.get("message"), dict):
                msg = obj["message"]
                msg_model = str(msg.get("model") or model_val or "") or None
                if msg_model and not model_val:
                    model_val = msg_model
                msg_id = str(msg.get("id") or obj.get("request_id") or obj.get("uuid") or f"L{line_no}")

                if isinstance(msg.get("usage"), dict):
                    inc = _extract_claude_usage_fields(msg["usage"])
                    existing = claude_msg_usage_by_key.get(msg_id)
                    if existing is None:
                        claude_msg_usage_by_key[msg_id] = {
                            "billing_id": eid("teamup_billing", launch_name, attempt_index, "claude_msg", msg_id),
                            "launch_id": launch_id,
                            "launch_name": launch_name,
                            "attempt_id": current_attempt_id,
                            "provider": provider,
                            "provider_session_id": provider_session_id,
                            "model": msg_model,
                            "message_id": msg_id,
                            "scope": "message_deduped",
                            "cost_scope": "token_only",
                            "cost_status": "unknown",
                            "cost_usd": None,
                            **inc,
                            "observed_in": [f"{current_events_name}#L{line_no}"],
                            "deduped_duplicate_reports": 0,
                            "included_in_launch_total": False,
                        }
                    else:
                        # Repeated block for the same message.id: take max counters, count dedupe!
                        existing["deduped_duplicate_reports"] += 1
                        deduped_duplicate_reports += 1
                        existing["observed_in"].append(f"{current_events_name}#L{line_no}")
                        for tk in (
                            "input_tokens",
                            "cache_read_input_tokens",
                            "cache_creation_input_tokens",
                            "output_tokens",
                            "thinking_tokens",
                        ):
                            if inc[tk] > existing[tk]:
                                existing[tk] = inc[tk]

                content = msg.get("content")
                blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if isinstance(content, str) else [])
                for bi, blk in enumerate(blocks):
                    if not isinstance(blk, dict):
                        continue
                    bt = str(blk.get("type") or "")
                    if bt in ("thinking", "redacted_thinking"):
                        t_txt = blk.get("thinking") if isinstance(blk.get("thinking"), str) else ""
                        push_event(
                            line_no=line_no,
                            block_index=bi,
                            role="assistant",
                            kind="thinking",
                            text=t_txt,
                            content_json=blk,
                            ts_val=ts_val,
                            native_id=f"{msg_id}:b{bi}",
                            ev_model=msg_model,
                            source_flags={"event_type": "assistant", "block_type": bt, "message_id": msg_id},
                        )
                    elif bt == "text":
                        push_event(
                            line_no=line_no,
                            block_index=bi,
                            role="assistant",
                            kind="message",
                            text=blk.get("text") if isinstance(blk.get("text"), str) else "",
                            content_json=blk,
                            ts_val=ts_val,
                            native_id=f"{msg_id}:b{bi}",
                            ev_model=msg_model,
                            source_flags={"event_type": "assistant", "block_type": bt, "message_id": msg_id},
                        )
                    elif bt in ("tool_use", "server_tool_use", "mcp_tool_use"):
                        tname = str(blk.get("name") or "tool")
                        push_event(
                            line_no=line_no,
                            block_index=bi,
                            role="assistant",
                            kind="tool_call",
                            text=f"{tname}\n{json.dumps(blk.get('input'), ensure_ascii=False, sort_keys=True)}",
                            content_json=blk,
                            ts_val=ts_val,
                            native_id=str(blk.get("id") or f"{msg_id}:b{bi}"),
                            ev_model=msg_model,
                            source_flags={"event_type": "assistant", "block_type": bt, "tool": tname, "message_id": msg_id},
                        )
                    else:
                        push_event(
                            line_no=line_no,
                            block_index=bi,
                            role="meta",
                            kind="meta",
                            text="",
                            content_json=blk,
                            ts_val=ts_val,
                            native_id=f"{msg_id}:b{bi}",
                            ev_model=msg_model,
                            source_flags={"event_type": "assistant", "block_type": bt, "message_id": msg_id},
                        )
                continue

            # 5. Claude user / tool_result event
            if etype == "user" and isinstance(obj.get("message"), dict):
                msg = obj["message"]
                content = msg.get("content")
                blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if isinstance(content, str) else [])
                for bi, blk in enumerate(blocks):
                    if not isinstance(blk, dict):
                        continue
                    bt = str(blk.get("type") or "")
                    if bt == "tool_result":
                        c_val = blk.get("content")
                        txt_out = c_val if isinstance(c_val, str) else json.dumps(c_val, ensure_ascii=False)
                        push_event(
                            line_no=line_no,
                            block_index=bi,
                            role="tool",
                            kind="tool_result",
                            text=txt_out,
                            content_json=blk,
                            ts_val=ts_val,
                            native_id=str(blk.get("tool_use_id") or f"L{line_no}:b{bi}"),
                            source_flags={"event_type": "user", "block_type": bt, "is_error": bool(blk.get("is_error", False))},
                        )
                    else:
                        push_event(
                            line_no=line_no,
                            block_index=bi,
                            role="user",
                            kind="message",
                            text=blk.get("text") if isinstance(blk.get("text"), str) else "",
                            content_json=blk,
                            ts_val=ts_val,
                            native_id=f"L{line_no}:b{bi}",
                            source_flags={"event_type": "user", "block_type": bt},
                        )
                continue

            # 6. Claude Tier-2 stream_event / content_block_delta partial deltas
            if etype in ("stream_event", "content_block_delta"):
                ev_inner = obj.get("event") if isinstance(obj.get("event"), dict) else obj
                delta = ev_inner.get("delta") if isinstance(ev_inner.get("delta"), dict) else {}
                dtype = str(delta.get("type") or "")
                if dtype in ("thinking_delta", "signature_delta"):
                    push_event(
                        line_no=line_no,
                        block_index=int(ev_inner.get("index") or 0),
                        role="assistant",
                        kind="thinking",
                        text=delta.get("thinking") if isinstance(delta.get("thinking"), str) else "",
                        content_json=obj,
                        ts_val=ts_val,
                        native_id=f"delta:{line_no}",
                        source_flags={"event_type": etype, "delta_type": dtype, "partial_delta": True},
                    )
                else:
                    push_event(
                        line_no=line_no,
                        block_index=0,
                        role="meta",
                        kind="meta",
                        text=delta.get("text") if isinstance(delta.get("text"), str) else "",
                        content_json=obj,
                        ts_val=ts_val,
                        native_id=f"delta:{line_no}",
                        source_flags={"event_type": etype, "delta_type": dtype, "partial_delta": True},
                    )
                continue

            # 7. Antigravity single-JSON response format ({conversation_id, status, response})
            if not etype and ("response" in obj or "conversation_id" in obj):
                resp_txt = obj.get("response") if isinstance(obj.get("response"), str) else ""
                push_event(
                    line_no=line_no,
                    block_index=0,
                    role="assistant",
                    kind="message" if resp_txt else "meta",
                    text=resp_txt,
                    content_json=obj,
                    ts_val=ts_val,
                    native_id=str(obj.get("conversation_id") or f"L{line_no}"),
                    source_flags={"event_type": "agy_response", "status": obj.get("status")},
                )
                continue

            # 8. Preserved metadata / lifecycle / error records (thread.started, turn.started, error, unknown)
            err_msg = obj.get("message") if isinstance(obj.get("message"), str) else ""
            push_event(
                line_no=line_no,
                block_index=0,
                role="system" if etype == "error" else "meta",
                kind="meta",
                text=err_msg,
                content_json=obj,
                ts_val=ts_val,
                native_id=f"{etype or 'rec'}:{line_no}",
                source_flags={"event_type": etype or "unknown"},
            )

    if provider == "codex" and provider_session_id:
        _enrich_codex_rollout_timestamps(provider_session_id, events_out)

    # Append deduped Claude message-level billing observations (marked included_in_launch_total=False when launch_result exists)
    has_launch_result = launch_result_billing is not None
    for msg_key in sorted(claude_msg_usage_by_key.keys()):
        obs = claude_msg_usage_by_key[msg_key]
        obs["included_in_launch_total"] = not has_launch_result
        billing_observations.append(obs)

    # Reconcile result.json cost_usd against events.jsonl result billing observation (ZERO double-counting!)
    res_cost = result_doc.get("cost_usd")
    if res_cost is not None:
        res_cost_f = float(res_cost)
        if launch_result_billing is not None:
            if launch_result_billing["cost_usd"] is None:
                launch_result_billing["cost_usd"] = res_cost_f
                launch_result_billing["cost_status"] = "reported"
                launch_result_billing["observed_in"].append("result.json")
            elif abs(float(launch_result_billing["cost_usd"]) - res_cost_f) < 1e-6:
                launch_result_billing["observed_in"].append("result.json")
                launch_result_billing["deduped_duplicate_reports"] += 1
                deduped_duplicate_reports += 1
            else:
                # Preserve distinct conflict explicitly without overwriting
                billing_observations.append(
                    {
                        "billing_id": eid("teamup_billing", launch_name, "result_json_conflict", res_cost_f),
                        "launch_id": launch_id,
                        "launch_name": launch_name,
                        "attempt_id": current_attempt_id,
                        "provider": provider,
                        "provider_session_id": provider_session_id,
                        "model": model_val,
                        "scope": "result_json_conflict",
                        "cost_scope": "conflict_unresolved",
                        "cost_status": "conflict",
                        "cost_usd": res_cost_f,
                        "input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                        "output_tokens": 0,
                        "thinking_tokens": 0,
                        "observed_in": ["result.json"],
                        "deduped_duplicate_reports": 0,
                        "included_in_launch_total": False,
                    }
                )
        else:
            launch_result_billing = {
                "billing_id": eid("teamup_billing", launch_name, 1, "result_json", provider_session_id or ""),
                "launch_id": launch_id,
                "launch_name": launch_name,
                "attempt_id": eid("teamup_attempt", launch_name, 1),
                "provider": provider,
                "provider_session_id": provider_session_id,
                "model": model_val,
                "scope": "result_json",
                "cost_scope": "launch_reported",
                "cost_status": "reported",
                "cost_usd": res_cost_f,
                "input_tokens": 0,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "output_tokens": 0,
                "thinking_tokens": 0,
                "observed_in": ["result.json"],
                "deduped_duplicate_reports": 0,
                "included_in_launch_total": True,
            }
            billing_observations.append(launch_result_billing)

    # Finalize Attempt objects
    for a_idx in sorted(attempt_line_counts.keys()):
        attempts.append(
            {
                "attempt_id": eid("teamup_attempt", launch_name, a_idx),
                "launch_id": launch_id,
                "launch_name": launch_name,
                "attempt_index": a_idx,
                "provider": provider,
                "provider_session_id": provider_session_id,
                "model": model_val,
                "state": attempt_states.get(a_idx, state),
                "exit_code": exit_code if a_idx == max(attempt_line_counts.keys()) else None,
                "started_utc": attempt_started_ts.get(a_idx),
                "ended_utc": attempt_ended_ts.get(a_idx),
                "raw_event_line_count": attempt_line_counts[a_idx],
            }
        )

    # Backfill provider_session_id discovered mid-stream onto earlier events in the same launch
    if provider_session_id:
        for ev in events_out:
            if not ev["provider_session_id"]:
                ev["provider_session_id"] = provider_session_id
        for obs in billing_observations:
            if not obs["provider_session_id"]:
                obs["provider_session_id"] = provider_session_id

    canonical_billing = launch_result_billing
    if canonical_billing is None:
        turn_obs = [b for b in billing_observations if b.get("included_in_launch_total")]
        if len(turn_obs) == 1:
            canonical_billing = turn_obs[0]
        elif len(turn_obs) > 1:
            canonical_billing = {
                "billing_id": eid("teamup_billing", launch_name, "launch_sum"),
                "launch_id": launch_id,
                "launch_name": launch_name,
                "attempt_id": current_attempt_id,
                "provider": provider,
                "provider_session_id": provider_session_id,
                "model": model_val,
                "scope": "launch_aggregated_turns",
                "cost_scope": "unknown",
                "cost_status": "unknown",
                "cost_usd": None,
                "input_tokens": sum(b["input_tokens"] for b in turn_obs),
                "cache_read_input_tokens": sum(b["cache_read_input_tokens"] for b in turn_obs),
                "cache_creation_input_tokens": sum(b["cache_creation_input_tokens"] for b in turn_obs),
                "output_tokens": sum(b["output_tokens"] for b in turn_obs),
                "thinking_tokens": sum(b["thinking_tokens"] for b in turn_obs),
                "observed_in": [o for b in turn_obs for o in b["observed_in"]],
                "deduped_duplicate_reports": sum(b["deduped_duplicate_reports"] for b in turn_obs),
                "included_in_launch_total": True,
            }

    return {
        "launch_id": launch_id,
        "launch_name": launch_name,
        "run_dir": str(rdir),
        "provider": provider,
        "agent": agent_raw or provider,
        "model": model_val,
        "state": state,
        "exit_code": exit_code,
        "provider_session_id": provider_session_id,
        "thread": result_doc.get("thread"),
        "cwd": result_doc.get("cwd"),
        "brief_path": result_doc.get("brief"),
        "open_mode": bool(result_doc.get("open", False)),
        "write_mode": bool(result_doc.get("write", False)),
        "started": started,
        "started_utc": started_utc,
        "ended": ended,
        "ended_utc": ended_utc,
        "verdict": result_doc.get("verdict"),
        "verdict_text": result_doc.get("verdict_text"),
        "raw_event_line_count": raw_event_line_count,
        "events_sha256": file_digests.get(events_path.name if events_path else "events.jsonl"),
        "result_sha256": file_digests.get("result.json"),
        "file_digests": file_digests,
        "prompt_text": prompt_text,
        "reply_text": reply_text,
        "meta": meta_doc,
        "decision_capture": decision_capture_doc,
        "attempts": attempts,
        "billing_observations": billing_observations,
        "canonical_billing": canonical_billing,
        "events": events_out,
        "stats": {
            "raw_event_line_count": raw_event_line_count,
            "decoded_event_count": len(events_out),
            "thinking_count": thinking_count,
            "thinking_chars": thinking_chars,
            "opaque_block_count": opaque_block_count,
            "tool_event_count": tool_event_count,
            "attempt_count": len(attempts),
            "billing_observation_count": len(billing_observations),
            "deduped_duplicate_billing_reports": deduped_duplicate_reports,
        },
    }


def merge_decoded_launches(
    decoded_launches: list[dict[str, Any]],
    *,
    board: dict[str, Any] | None = None,
    root_id: str | None = None,
    root_path: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Order-independently and idempotently assemble Launches, Attempts, Provider Sessions, Billing, and Events.

    Deduplicates repeated launches by `launch_id`, sorts canonically, and links launches to
    Provider Sessions strictly by explicit `(provider, provider_session_id)` without ever
    inferring links from timestamps.
    """
    unique_by_id: dict[str, dict[str, Any]] = {}
    for launch in decoded_launches:
        lid = launch["launch_id"]
        prev = unique_by_id.get(lid)
        if prev is None:
            unique_by_id[lid] = launch
        else:
            # Deterministic tie-breaker: prefer copy with more event lines, then matching digest
            if launch["raw_event_line_count"] > prev["raw_event_line_count"]:
                unique_by_id[lid] = launch

    ordered_launches = sorted(
        unique_by_id.values(),
        key=lambda l: (l.get("started_utc") or "", l["launch_name"]),
    )

    all_attempts: list[dict[str, Any]] = []
    all_billing: list[dict[str, Any]] = []
    all_events: list[dict[str, Any]] = []
    sessions_map: dict[tuple[str, str], dict[str, Any]] = {}
    providers_set: set[str] = set()
    models_set: set[str] = set()
    ts_candidates: list[str] = []

    completed_count = 0
    timeout_count = 0
    error_count = 0
    raw_event_line_total = 0

    for launch in ordered_launches:
        raw_event_line_total += int(launch.get("raw_event_line_count") or 0)
        st = launch.get("state") or "unknown"
        if st == "done":
            completed_count += 1
        elif st == "timeout":
            timeout_count += 1
        elif st in ("error", "failed"):
            error_count += 1

        if launch.get("provider"):
            providers_set.add(launch["provider"])
        if launch.get("model"):
            models_set.add(launch["model"])
        for t in (launch.get("started_utc"), launch.get("ended_utc")):
            if t:
                ts_candidates.append(t)

        all_attempts.extend(launch.get("attempts") or [])
        all_billing.extend(launch.get("billing_observations") or [])
        all_events.extend(launch.get("events") or [])

        psid = launch.get("provider_session_id")
        if psid:
            skey = (launch["provider"], psid)
            sess = sessions_map.get(skey)
            if sess is None:
                sess = {
                    "provider_session_key": f"{launch['provider']}:{psid}",
                    "provider": launch["provider"],
                    "session_id": psid,
                    "models_observed": [],
                    "launch_ids": [],
                    "launch_names": [],
                    "attempt_ids": [],
                    "states": [],
                    "completed_count": 0,
                    "timeout_count": 0,
                    "error_count": 0,
                    "explicit_link_basis": "provider_session_id",
                    "inferred_from_timestamps": False,
                }
                sessions_map[skey] = sess
            if launch.get("model") and launch["model"] not in sess["models_observed"]:
                sess["models_observed"].append(launch["model"])
            sess["launch_ids"].append(launch["launch_id"])
            sess["launch_names"].append(launch["launch_name"])
            for att in launch.get("attempts") or []:
                sess["attempt_ids"].append(att["attempt_id"])
            sess["states"].append(st)
            if st == "done":
                sess["completed_count"] += 1
            elif st == "timeout":
                sess["timeout_count"] += 1
            elif st in ("error", "failed"):
                sess["error_count"] += 1

    provider_sessions = sorted(
        sessions_map.values(),
        key=lambda s: (s["provider"], s["session_id"]),
    )

    # Sort events deterministically by canonical (launch_name, attempt_index, line_no, block_index)
    all_events.sort(
        key=lambda e: (
            e["launch_name"],
            int(e["attempt_index"]),
            int(e["line_no"]),
            int(e["block_index"]),
        )
    )

    # Usage & cost accounting: show each launch independently AND compute session-deduped total
    per_launch_reported_costs: dict[str, float] = {}
    session_cumulative_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    standalone_reported_costs: list[float] = []

    for launch in ordered_launches:
        cb = launch.get("canonical_billing")
        if not cb or cb.get("cost_usd") is None:
            continue
        cost_val = float(cb["cost_usd"])
        per_launch_reported_costs[launch["launch_name"]] = cost_val
        psid = launch.get("provider_session_id")
        if psid:
            session_cumulative_groups.setdefault((launch["provider"], psid), []).append(cb)
        else:
            standalone_reported_costs.append(cost_val)

    deduped_total_cost_usd = sum(standalone_reported_costs)
    has_cumulative_resumed_cost = False
    for skey, obs_list in sorted(session_cumulative_groups.items()):
        if any(o.get("cost_scope") == "session_cumulative_reported" for o in obs_list):
            has_cumulative_resumed_cost = True
            deduped_total_cost_usd += max(float(o["cost_usd"]) for o in obs_list)
        else:
            deduped_total_cost_usd += sum(float(o["cost_usd"]) for o in obs_list)

    board_obj = board or {
        "board_path": None,
        "exists": False,
        "board_sha256": None,
        "tables": [],
        "agents": [],
        "messages": [],
        "findings": [],
        "rounds": [],
        "cursors": [],
        "stats": {
            "agent_count": 0,
            "message_count": 0,
            "finding_count": 0,
            "verified_finding_count": 0,
            "open_finding_count": 0,
            "round_count": 0,
            "trace_anchor_count": 0,
            "quoted_excerpt_count": 0,
        },
    }

    for msg in board_obj.get("messages") or []:
        if msg.get("ts_utc"):
            ts_candidates.append(msg["ts_utc"])
    for f in board_obj.get("findings") or []:
        if f.get("updated_ts_utc"):
            ts_candidates.append(f["updated_ts_utc"])

    ts_candidates.sort()

    return {
        "root_id": root_id or eid("teamup_root", label or root_path or "root"),
        "label": label or (Path(root_path).parent.name if root_path else "teamup"),
        "root_path": root_path,
        "launches": ordered_launches,
        "attempts": all_attempts,
        "provider_sessions": provider_sessions,
        "billing_observations": all_billing,
        "events": all_events,
        "board": board_obj,
        "usage_summary": {
            "per_launch_reported_cost_usd": per_launch_reported_costs,
            "deduped_total_cost_usd": round(deduped_total_cost_usd, 7),
            "sum_launch_reported_cost_usd": round(sum(per_launch_reported_costs.values()), 7),
            "has_cumulative_resumed_cost": has_cumulative_resumed_cost,
            "deduped_duplicate_reports": sum(
                int(l["stats"]["deduped_duplicate_billing_reports"]) for l in ordered_launches
            ),
        },
        "summary": {
            "raw_event_line_count": raw_event_line_total,
            "decoded_event_count": len(all_events),
            "launch_count": len(ordered_launches),
            "attempt_count": len(all_attempts),
            "provider_session_count": len(provider_sessions),
            "completed_count": completed_count,
            "timeout_count": timeout_count,
            "error_count": error_count,
            "thinking_count": sum(int(l["stats"]["thinking_count"]) for l in ordered_launches),
            "thinking_chars": sum(int(l["stats"]["thinking_chars"]) for l in ordered_launches),
            "opaque_block_count": sum(int(l["stats"]["opaque_block_count"]) for l in ordered_launches),
            "providers": sorted(providers_set),
            "models": sorted(models_set),
            "board_message_count": board_obj["stats"]["message_count"],
            "finding_count": board_obj["stats"]["finding_count"],
            "verified_finding_count": board_obj["stats"]["verified_finding_count"],
            "round_count": board_obj["stats"]["round_count"],
            "trace_anchor_count": board_obj["stats"]["trace_anchor_count"],
            "quoted_excerpt_count": board_obj["stats"]["quoted_excerpt_count"],
            "earliest_ts_utc": ts_candidates[0] if ts_candidates else None,
            "latest_ts_utc": ts_candidates[-1] if ts_candidates else None,
            "timestamp_inference_used": False,
            "inferred_links_count": 0,
        },
    }


def _resolve_root_components(
    root_path: str | Path,
    board_path: str | Path | None = None,
) -> tuple[Path | None, Path | None, str]:
    """Resolve `(runs_dir, board_file, label)` from a `.teamup` dir, repo dir, rescued runs dir, or board file."""
    rp = Path(root_path)
    explicit_board = Path(board_path) if board_path else None

    if rp.is_file() and rp.suffix == ".sqlite":
        return None, rp, rp.stem.replace("__", "/")

    if rp.name == ".teamup" and rp.is_dir():
        runs_d = rp / "runs" if (rp / "runs").is_dir() else None
        b_file = explicit_board or (rp / "board.sqlite" if (rp / "board.sqlite").is_file() else None)
        lbl = "Dec 11 Cross-Lab First Proof" if rp.resolve() == FIRST_PROOF_ROOT.resolve() else (rp.parent.name or "home")
        return runs_d, b_file, lbl

    if (rp / ".teamup").is_dir():
        td = rp / ".teamup"
        runs_d = td / "runs" if (td / "runs").is_dir() else None
        b_file = explicit_board or (td / "board.sqlite" if (td / "board.sqlite").is_file() else None)
        return runs_d, b_file, rp.name

    # Rescued Phase 0 layout: .../teamup/runs/<encoded>__runs paired with .../teamup/boards/<encoded>__board.sqlite
    if rp.is_dir() and rp.name.endswith("__runs"):
        prefix = rp.name[: -len("__runs")]
        b_file = explicit_board
        if b_file is None:
            cand = rp.parent.parent / "boards" / f"{prefix}__board.sqlite"
            if cand.is_file():
                b_file = cand
        lbl = prefix.replace("__", "/").replace("/.teamup", "").lstrip(".") or "home"
        return rp, b_file, lbl

    # Direct runs directory (e.g., passed `<repo>/.teamup/runs`)
    if rp.is_dir() and rp.name == "runs":
        b_file = explicit_board or (rp.parent / "board.sqlite" if (rp.parent / "board.sqlite").is_file() else None)
        lbl = rp.parent.parent.name if rp.parent.name == ".teamup" else rp.parent.name
        return rp, b_file, lbl

    return rp if rp.is_dir() else None, explicit_board, rp.name


def decode_teamup_root(
    root_path: str | Path,
    *,
    launch_dirs: list[str | Path] | None = None,
    board_path: str | Path | None = None,
    root_id: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Decode a Teamup root (live `.teamup`, rescued `teamup/runs/*__runs`, or explicit launch list)."""
    runs_dir, resolved_board, default_label = _resolve_root_components(root_path, board_path)

    target_dirs: list[Path] = []
    if launch_dirs is not None:
        target_dirs = [Path(d) for d in launch_dirs if Path(d).is_dir()]
    elif runs_dir is not None and runs_dir.is_dir():
        for child in sorted(p for p in runs_dir.iterdir() if p.is_dir()):
            if any(
                (child / f).is_file()
                for f in ("result.json", "events.jsonl", "events.jsonl.zst", "prompt.md")
            ):
                target_dirs.append(child)

    decoded_launches = [decode_teamup_launch(d) for d in target_dirs]
    board_decoded = decode_board_sqlite(resolved_board) if resolved_board is not None else None

    return merge_decoded_launches(
        decoded_launches,
        board=board_decoded,
        root_id=root_id,
        root_path=str(Path(root_path)),
        label=label or default_label,
    )


def _quick_root_descriptor(
    *,
    root_id: str,
    label: str,
    repo_name: str,
    source: str,
    root_path: Path,
    runs_dir: Path | None,
    board_path: Path | None,
    is_first_proof: bool = False,
) -> dict[str, Any]:
    run_dirs: list[Path] = []
    latest_mtime = 0.0
    if runs_dir and runs_dir.is_dir():
        for child in runs_dir.iterdir():
            if not child.is_dir():
                continue
            if any((child / f).is_file() for f in ("result.json", "events.jsonl", "events.jsonl.zst")):
                run_dirs.append(child)
                try:
                    latest_mtime = max(latest_mtime, child.stat().st_mtime)
                except OSError:
                    pass
    if board_path and board_path.is_file():
        try:
            latest_mtime = max(latest_mtime, board_path.stat().st_mtime)
        except OSError:
            pass

    latest_iso = (
        datetime.fromtimestamp(latest_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if latest_mtime > 0
        else None
    )
    return {
        "root_id": root_id,
        "label": label,
        "repo_name": repo_name,
        "source": source,
        "root_path": str(root_path),
        "runs_dir": str(runs_dir) if runs_dir else None,
        "board_path": str(board_path) if board_path else None,
        "run_count": len(run_dirs),
        "has_board": bool(board_path and board_path.is_file()),
        "is_first_proof": is_first_proof,
        "latest_mtime_utc": latest_iso,
    }


def _canonical_repo_key_from_live_teamup(teamup_dir: Path) -> str:
    try:
        rel = teamup_dir.resolve().relative_to(Path.home().resolve())
        return "__".join(rel.parts)
    except ValueError:
        return str(teamup_dir.resolve())


def discover_teamup_roots(
    extra_roots: list[str | Path] | None = None,
    *,
    include_rescue: bool = True,
) -> list[dict[str, Any]]:
    """Discover real Teamup roots across Dec 11 First Proof, active repos, Phase 0 rescue, and extra roots."""
    roots: list[dict[str, Any]] = []
    seen_root_paths: set[str] = set()
    seen_encoded_keys: set[str] = set()

    # 1. Dec 11 Cross-Lab First Proof root (always pinned first when present)
    if FIRST_PROOF_ROOT.is_dir():
        fp_key = str(FIRST_PROOF_ROOT.resolve())
        seen_root_paths.add(fp_key)
        roots.append(
            _quick_root_descriptor(
                root_id="first-proof-20261211",
                label="Dec 11 Cross-Lab Architecture Review (First Proof)",
                repo_name="tfInsights-first-proof",
                source="first_proof",
                root_path=FIRST_PROOF_ROOT,
                runs_dir=FIRST_PROOF_ROOT / "runs" if (FIRST_PROOF_ROOT / "runs").is_dir() else None,
                board_path=FIRST_PROOF_ROOT / "board.sqlite" if (FIRST_PROOF_ROOT / "board.sqlite").is_file() else None,
                is_first_proof=True,
            )
        )

    # 2. Live home ~/.teamup and recursive active projects under ~/projects/active
    home_teamup = Path.home() / ".teamup"
    if home_teamup.is_dir():
        hk = str(home_teamup.resolve())
        seen_root_paths.add(hk)
        seen_encoded_keys.add(".teamup")
        roots.append(
            _quick_root_descriptor(
                root_id=eid("teamup_root", "live", ".teamup"),
                label="Home (~/.teamup)",
                repo_name="home",
                source="live",
                root_path=home_teamup,
                runs_dir=home_teamup / "runs" if (home_teamup / "runs").is_dir() else None,
                board_path=home_teamup / "board.sqlite" if (home_teamup / "board.sqlite").is_file() else None,
            )
        )

    if ACTIVE_PROJECTS_DIR.is_dir():
        for dirpath, dirnames, _ in os.walk(ACTIVE_PROJECTS_DIR):
            if ".teamup" in dirnames:
                td = Path(dirpath) / ".teamup"
                dirnames.remove(".teamup")
                rk = str(td.resolve())
                if rk not in seen_root_paths:
                    seen_root_paths.add(rk)
                    enc_key = _canonical_repo_key_from_live_teamup(td)
                    seen_encoded_keys.add(enc_key)
                    rel_repo = str(Path(dirpath).relative_to(ACTIVE_PROJECTS_DIR))
                    roots.append(
                        _quick_root_descriptor(
                            root_id=eid("teamup_root", "live", enc_key),
                            label=rel_repo,
                            repo_name=rel_repo.split("/", 1)[0],
                            source="live",
                            root_path=td,
                            runs_dir=td / "runs" if (td / "runs").is_dir() else None,
                            board_path=td / "board.sqlite" if (td / "board.sqlite").is_file() else None,
                        )
                    )
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d not in SKIP_WALK_DIRS
            )

    # 3. Rescued Phase 0 Teamup roots not already represented by live roots
    if include_rescue and PHASE0_RESCUE_TEAMUP_DIR.is_dir():
        runs_container = PHASE0_RESCUE_TEAMUP_DIR / "runs"
        boards_container = PHASE0_RESCUE_TEAMUP_DIR / "boards"
        rescue_keys: set[str] = set()
        if runs_container.is_dir():
            for d in runs_container.iterdir():
                if d.is_dir() and d.name.endswith("__runs"):
                    rescue_keys.add(d.name[: -len("__runs")])
        if boards_container.is_dir():
            for f in boards_container.iterdir():
                if f.is_file() and f.name.endswith("__board.sqlite"):
                    rescue_keys.add(f.name[: -len("__board.sqlite")])

        for rkey in sorted(rescue_keys):
            if rkey in seen_encoded_keys:
                continue
            rdir = runs_container / f"{rkey}__runs"
            bfile = boards_container / f"{rkey}__board.sqlite"
            r_use = rdir if rdir.is_dir() else None
            b_use = bfile if bfile.is_file() else None
            if r_use is None and b_use is None:
                continue
            anchor_path = r_use or b_use
            assert anchor_path is not None
            clean_label = rkey.replace("__", "/").replace("/.teamup", "").lstrip(".") or "home"
            roots.append(
                _quick_root_descriptor(
                    root_id=eid("teamup_root", "rescue", rkey),
                    label=f"{clean_label} (Phase 0 Rescue)",
                    repo_name=clean_label.split("/")[-1],
                    source="rescue",
                    root_path=anchor_path,
                    runs_dir=r_use,
                    board_path=b_use,
                )
            )

    # 4. Caller-supplied extra roots
    for extra in extra_roots or []:
        ep = Path(extra)
        if not ep.exists():
            continue
        runs_d, b_file, lbl = _resolve_root_components(ep)
        ek = str(ep.resolve())
        if ek in seen_root_paths:
            continue
        seen_root_paths.add(ek)
        roots.append(
            _quick_root_descriptor(
                root_id=eid("teamup_root", "custom", ek),
                label=lbl,
                repo_name=lbl,
                source="custom",
                root_path=ep,
                runs_dir=runs_d,
                board_path=b_file,
            )
        )

    # Sort: First Proof pinned first, then descending by latest_mtime_utc and run_count
    roots.sort(
        key=lambda r: (
            0 if r["is_first_proof"] else 1,
            -(1 if r["latest_mtime_utc"] else 0),
            "" if not r["latest_mtime_utc"] else r["latest_mtime_utc"],
        )
    )
    # Re-sort non-first-proof cleanly in reverse chronological order
    fp_roots = [r for r in roots if r["is_first_proof"]]
    other_roots = sorted(
        [r for r in roots if not r["is_first_proof"]],
        key=lambda r: (r["latest_mtime_utc"] or "", r["run_count"], r["label"]),
        reverse=True,
    )
    return fp_roots + other_roots


def discover_rescued_board_paths(rescue_teamup_dir: str | Path = PHASE0_RESCUE_TEAMUP_DIR) -> list[Path]:
    """Return all rescued `board.sqlite` files under Phase 0 rescue."""
    bdir = Path(rescue_teamup_dir) / "boards"
    if not bdir.is_dir():
        return []
    return sorted(
        p for p in bdir.iterdir() if p.is_file() and p.name.endswith(".sqlite")
    )


def normalize_teamup_events_to_warehouse_rows(
    decoded_root: dict[str, Any],
    *,
    host: str = "mac",
) -> list[dict[str, Any]]:
    """Project decoded Teamup events into `v2/readers/common.py` `EVENT_FIELDS` rows."""
    rows: list[dict[str, Any]] = []
    for ev in decoded_root.get("events") or []:
        ev_role = ev["role"]
        turn_origin = (
            "agent_brief"
            if ev_role == "user"
            else ("system_message" if ev_role == "system" else "subagent")
        )
        rows.append(
            {
                "event_id": ev["event_id"],
                "product": "teamup",
                "client": ev["provider"],
                "account": None,
                "host": host,
                "session_id": ev["provider_session_id"] or ev["launch_id"],
                "session_title": ev["launch_name"],
                "parent_session_id": decoded_root.get("root_id"),
                "is_subagent": True,
                "seq": int(ev["seq"]),
                "native_id": ev.get("native_id"),
                "parent_native_id": None,
                "on_main_path": True,
                "ts_utc": to_ts(ev.get("ts_utc")),
                "role": ev_role,
                "kind": ev["kind"],
                "model": ev.get("model"),
                "text": ev.get("text"),
                "content_json": js(ev.get("content_json")),
                "attachments": None,
                "source_flags": js(
                    {
                        **(ev.get("source_flags") or {}),
                        "turnOrigin": turn_origin,
                        "subagentRole": ev["provider"],
                        "launch_id": ev["launch_id"],
                        "attempt_id": ev["attempt_id"],
                        "opaque_fields": ev.get("opaque_fields") or [],
                    }
                ),
                "cwd": None,
                "git_branch": None,
                "lake_path": decoded_root.get("root_path") or "",
                "locator": ev["locator"],
            }
        )
    return rows


__all__ = [
    "FIRST_PROOF_ROOT",
    "FIRST_PROOF_LAUNCH_NAMES",
    "PHASE0_RESCUE_TEAMUP_DIR",
    "ACTIVE_PROJECTS_DIR",
    "discover_teamup_roots",
    "discover_rescued_board_paths",
    "decode_board_sqlite",
    "decode_teamup_launch",
    "decode_teamup_root",
    "merge_decoded_launches",
    "normalize_teamup_events_to_warehouse_rows",
]
