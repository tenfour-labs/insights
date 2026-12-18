"""Tier 3/4 incremental (inode, byte_offset) live run tailer for TF Insights.

Tails active `.teamup/runs/*/events.jsonl`, Tier 1 pass-through JSONL journals,
and active `board.sqlite` databases (strictly via `sqlite3.Connection.backup`
into an in-memory snapshot, never locking live writers).

Handles partial trailing lines, split multi-byte UTF-8 sequences, file
truncation and inode rotation, monotonic cursor_seq resume across disconnects,
100% verbatim raw opaque provider payload preservation (INV-06), and exact
1-to-1 live-vs-archive parity verification.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

V2_DIR = Path(__file__).resolve().parent.parent
if str(V2_DIR) not in sys.path:
    sys.path.insert(0, str(V2_DIR))

try:
    import zstandard as zstd
except ImportError:  # pragma: no cover - zstandard is installed in v2/.venv
    zstd = None  # type: ignore[assignment]

try:
    from .passthroughLogger import extract_opaque_blobs
except ImportError:  # pragma: no cover - direct module execution fallback
    from passthroughLogger import extract_opaque_blobs  # type: ignore[no-redef]

from readers import teamupDecoder  # noqa: E402


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _backup_sqlite_to_memory(db_path: Path) -> sqlite3.Connection:
    """Copy db_path into an isolated in-memory SQLite DB via sqlite3.Connection.backup."""
    try:
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.OperationalError:
        src = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True, timeout=5.0)
    mem = sqlite3.connect(":memory:")
    try:
        src.backup(mem)
    finally:
        src.close()
    mem.row_factory = sqlite3.Row
    return mem


def _stat_sig(path: Path) -> tuple[bool, int, int, int]:
    try:
        st = path.stat()
        return (True, int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (False, 0, 0, 0)


def _classify_run_event(obj: Any) -> tuple[str, str, str]:
    """Classify a decoded Teamup events.jsonl JSON object into (event_type, kind, text)."""
    if not isinstance(obj, dict):
        return "trace_event", "meta", ""

    etype = str(obj.get("type") or "")
    # Codex item.started / item.completed
    if etype in ("item.started", "item.completed") and isinstance(obj.get("item"), dict):
        it = obj["item"]
        it_type = str(it.get("type") or "")
        if it_type == "reasoning":
            return "trace_event", "thinking", str(it.get("text") or "")
        if it_type == "agent_message":
            return "trace_event", "message", str(it.get("text") or "")
        if it_type in ("command_execution", "web_search", "file_change", "mcp_tool_call"):
            kind = "tool_call" if etype == "item.started" else "tool_result"
            txt = str(it.get("command") or it.get("aggregated_output") or it.get("output") or "")
            return "trace_event", kind, txt
        return "trace_event", "meta", str(it.get("text") or it.get("message") or "")

    # Claude streaming assistant message
    if etype == "assistant" and isinstance(obj.get("message"), dict):
        msg = obj["message"]
        content = msg.get("content")
        if isinstance(content, list):
            thinking_parts: list[str] = []
            text_parts: list[str] = []
            has_tool = False
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                bt = str(blk.get("type") or "")
                if bt in ("thinking", "redacted_thinking"):
                    if isinstance(blk.get("thinking"), str):
                        thinking_parts.append(blk["thinking"])
                elif bt == "text" and isinstance(blk.get("text"), str):
                    text_parts.append(blk["text"])
                elif bt in ("tool_use", "server_tool_use", "mcp_tool_use"):
                    has_tool = True
            if thinking_parts:
                return "trace_event", "thinking", "\n".join(thinking_parts)
            if has_tool:
                return "trace_event", "tool_call", "\n".join(text_parts)
            return "trace_event", "message", "\n".join(text_parts)

    # Claude partial stream_event / content_block_delta
    if etype in ("stream_event", "content_block_delta"):
        inner = obj.get("event") if isinstance(obj.get("event"), dict) else obj
        delta = inner.get("delta") if isinstance(inner.get("delta"), dict) else {}
        dtype = str(delta.get("type") or "")
        if dtype in ("thinking_delta", "signature_delta"):
            txt = delta.get("thinking") if isinstance(delta.get("thinking"), str) else ""
            return "trace_event", "thinking", txt
        txt = delta.get("text") if isinstance(delta.get("text"), str) else ""
        return "trace_event", "sse_delta", txt

    if etype == "result":
        return "trace_event", "result", str(obj.get("result") or "")

    if etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
        txt = obj.get("delta") if isinstance(obj.get("delta"), str) else ""
        return "trace_event", "thinking", txt

    return "trace_event", etype or "meta", str(obj.get("text") or obj.get("message") or "")


_TAIL_OVERLAP_BYTES = 4096


@dataclass
class _FileTailState:
    path: Path
    source_kind: str  # "run_events" | "passthrough_journal"
    launch_name: str | None = None
    attempt_index: int = 1
    inode: int = 0
    byte_offset: int = 0
    next_line_offset: int = 0
    line_no: int = 0
    partial_buf: bytes = b""
    tail_overlap: bytes = b""
    generation: int = 0
    rotations: int = 0
    zst_sig: tuple[bool, int, int, int] = field(default_factory=lambda: (False, 0, 0, 0))


class LiveRunTailer:
    """Incremental byte-offset tailer for Teamup runs, Tier 1 journals, and board.sqlite."""

    def __init__(
        self,
        root_dir: Path | str,
        journal_dir: Path | str | None = None,
        *,
        include_board: bool = True,
    ) -> None:
        raw_root = Path(root_dir).expanduser().resolve()
        if (
            (raw_root / ".teamup").is_dir()
            and not (raw_root / "runs").is_dir()
            and not (raw_root / "board.sqlite").is_file()
        ):
            self.teamup_dir = raw_root / ".teamup"
        else:
            self.teamup_dir = raw_root

        self.root_dir = raw_root
        self.journal_dir: Path | None = Path(journal_dir).expanduser().resolve() if journal_dir is not None else None
        self.include_board = bool(include_board)

        self._lock = threading.Lock()
        self._cursor_seq = 0
        self._events: list[dict[str, Any]] = []
        self._file_states: dict[str, _FileTailState] = {}

        # Board tracking state (populated exclusively from sqlite3.Connection.backup snapshots)
        self._board_sig: tuple[tuple[bool, int, int, int], tuple[bool, int, int, int]] | None = None
        self._board_backups_completed = 0
        self._seen_message_ids: set[int] = set()
        self._seen_finding_states: dict[int, tuple[int, str, str | None, str]] = {}
        self._seen_anchor_ids: set[str] = set()
        self._seen_participant_states: dict[str, tuple[str, str, str | None]] = {}
        self._last_board_counts: dict[str, int] = {
            "messagesCount": 0,
            "findingsCount": 0,
            "traceAnchorsCount": 0,
            "participantsCount": 0,
        }

    def _discover_run_files(self) -> list[tuple[str, int, Path]]:
        runs_dir = self.teamup_dir / "runs"
        if not runs_dir.is_dir():
            return []
        found: list[tuple[str, int, Path]] = []
        for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            plain = entry / "events.jsonl"
            compressed = entry / "events.jsonl.zst"
            if plain.is_file():
                found.append((entry.name, 1, plain))
            elif compressed.is_file():
                found.append((entry.name, 1, compressed))
            retry_plain = entry / "events-retry.jsonl"
            retry_compressed = entry / "events-retry.jsonl.zst"
            if retry_plain.is_file():
                found.append((entry.name, 2, retry_plain))
            elif retry_compressed.is_file():
                found.append((entry.name, 2, retry_compressed))
        return found

    def _discover_journal_files(self) -> list[Path]:
        targets: list[Path] = []
        seen: set[str] = set()

        def add_dir_or_file(p: Path) -> None:
            if p.is_file() and p.suffix == ".jsonl":
                key = str(p.resolve())
                if key not in seen:
                    seen.add(key)
                    targets.append(p.resolve())
            elif p.is_dir():
                for child in sorted(p.glob("*.jsonl"), key=lambda x: x.name):
                    if child.is_file():
                        key = str(child.resolve())
                        if key not in seen:
                            seen.add(key)
                            targets.append(child.resolve())
                for nested in sorted(p.glob("*/*.jsonl"), key=lambda x: str(x)):
                    if nested.is_file():
                        key = str(nested.resolve())
                        if key not in seen:
                            seen.add(key)
                            targets.append(nested.resolve())

        if self.journal_dir is not None:
            add_dir_or_file(self.journal_dir)
        else:
            default_pt = self.teamup_dir / "passthrough"
            if default_pt.is_dir():
                add_dir_or_file(default_pt)
        # Also honor explicit passthrough_journal_path recorded in run result.json files
        runs_dir = self.teamup_dir / "runs"
        if runs_dir.is_dir():
            for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name):
                res_p = entry / "result.json"
                if not res_p.is_file():
                    continue
                try:
                    doc = json.loads(res_p.read_text(encoding="utf-8", errors="replace"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(doc, dict) and doc.get("passthrough_journal_path"):
                    add_dir_or_file(Path(str(doc["passthrough_journal_path"])).expanduser())
        return targets

    def _emit_unlocked(self, event: dict[str, Any]) -> dict[str, Any]:
        self._cursor_seq += 1
        event["cursor_seq"] = self._cursor_seq
        event.setdefault("observed_at_utc", _utc_now_iso())
        self._events.append(event)
        return event

    def _build_line_events(
        self,
        *,
        state: _FileTailState,
        line_no: int,
        line_byte_offset: int,
        raw_line_bytes: bytes,
    ) -> list[dict[str, Any]]:
        raw_stripped = raw_line_bytes[:-1] if raw_line_bytes.endswith(b"\r") else raw_line_bytes
        if not raw_stripped.strip():
            return []

        line_text = raw_stripped.decode("utf-8", errors="replace")
        raw_sha256 = _sha256_bytes(raw_stripped)
        parse_error: str | None = None
        parsed: Any = None
        try:
            parsed = json.loads(line_text)
        except json.JSONDecodeError as exc:
            parse_error = str(exc)

        if state.source_kind == "passthrough_journal":
            j_scope = f"{state.path.parent.name}/{state.path.name}"
            event_id = f"journal:{j_scope}:L{line_no}:B{line_byte_offset}"
            if isinstance(parsed, dict):
                opaque = parsed.get("opaque_blobs")
                if not isinstance(opaque, list) or not opaque:
                    opaque = extract_opaque_blobs(parsed.get("payload"))
                return [
                    {
                        "event_id": event_id,
                        "event_type": "trace_event",
                        "source": "passthrough_journal",
                        "source_file": str(state.path),
                        "generation": state.generation,
                        "line_no": line_no,
                        "block_index": 0,
                        "byte_offset": line_byte_offset,
                        "raw_line_sha256": raw_sha256,
                        "provider": parsed.get("provider"),
                        "run_id": parsed.get("run_id"),
                        "launch_id": parsed.get("launch_id"),
                        "role": "assistant" if parsed.get("kind") in ("thinking_delta", "opaque_blob") else "meta",
                        "kind": parsed.get("kind") or "meta",
                        "ts_utc": parsed.get("ts_utc"),
                        "text": parsed.get("text") or "",
                        "payload": parsed.get("payload") if "payload" in parsed else parsed,
                        "opaque_blobs": opaque,
                    }
                ]
            return [
                {
                    "event_id": event_id,
                    "event_type": "trace_event",
                    "source": "passthrough_journal",
                    "source_file": str(state.path),
                    "generation": state.generation,
                    "line_no": line_no,
                    "block_index": 0,
                    "byte_offset": line_byte_offset,
                    "raw_line_sha256": raw_sha256,
                    "role": "meta",
                    "kind": "parse_error",
                    "text": line_text,
                    "payload": {"parse_error": parse_error, "raw_line": line_text},
                    "opaque_blobs": [],
                }
            ]

        # Run events.jsonl line: decode through canonical teamupDecoder so live and archive IDs/kinds match 1-to-1.
        launch_name = state.launch_name or state.path.parent.name
        decoded_blocks = teamupDecoder.decode_run_event_object(
            parsed,
            launch_name=launch_name,
            line_no=line_no,
            raw_line=line_text,
            events_filename=state.path.name,
            attempt_index=state.attempt_index,
            parse_error=parse_error,
        )
        out_events: list[dict[str, Any]] = []
        for blk in decoded_blocks:
            cjson = blk.get("content_json")
            opaque = extract_opaque_blobs(cjson) if isinstance(cjson, (dict, list)) else []
            out_events.append(
                {
                    "event_id": blk["event_id"],
                    "event_type": "trace_event",
                    "source": "run_events",
                    "source_file": str(state.path),
                    "launch_id": blk["launch_id"],
                    "launch_name": launch_name,
                    "attempt_id": blk["attempt_id"],
                    "attempt_index": blk["attempt_index"],
                    "generation": state.generation,
                    "line_no": line_no,
                    "block_index": blk["block_index"],
                    "byte_offset": line_byte_offset,
                    "raw_line_sha256": raw_sha256,
                    "role": blk["role"],
                    "kind": blk["kind"],
                    "ts_utc": blk["ts_utc"],
                    "native_id": blk["native_id"],
                    "model": blk["model"],
                    "locator": blk["locator"],
                    "source_flags": blk["source_flags"],
                    "text": blk["text"],
                    "payload": cjson,
                    "content_json": cjson,
                    "opaque_fields": blk["opaque_fields"],
                    "opaque_blobs": opaque,
                }
            )
        return out_events

    def _poll_plain_jsonl_unlocked(self, state: _FileTailState) -> list[dict[str, Any]]:
        emitted: list[dict[str, Any]] = []
        try:
            st = state.path.stat()
        except OSError:
            return emitted

        # Detect inode replacement, file truncation, or in-place rewrite via trailing 4096-byte overlap.
        diverged = False
        if state.inode != 0 and (int(st.st_ino) != state.inode or int(st.st_size) < state.byte_offset):
            diverged = True
        elif state.inode != 0 and state.byte_offset > 0 and state.tail_overlap:
            span = len(state.tail_overlap)
            with state.path.open("rb") as chk_fh:
                chk_fh.seek(state.byte_offset - span)
                live_tail = chk_fh.read(span)
            if live_tail != state.tail_overlap:
                diverged = True

        if diverged:
            state.generation += 1
            state.rotations += 1
            state.inode = int(st.st_ino)
            state.byte_offset = 0
            state.next_line_offset = 0
            state.line_no = 0
            state.partial_buf = b""
            state.tail_overlap = b""
        elif state.inode == 0:
            state.inode = int(st.st_ino)

        if int(st.st_size) == state.byte_offset:
            return emitted

        with state.path.open("rb") as fh:
            fh.seek(state.byte_offset)
            chunk = fh.read()
        if not chunk:
            return emitted

        state.byte_offset += len(chunk)
        state.tail_overlap = (state.tail_overlap + chunk)[-_TAIL_OVERLAP_BYTES:]
        combined = state.partial_buf + chunk
        parts = combined.split(b"\n")
        complete_lines = parts[:-1]
        state.partial_buf = parts[-1]

        for raw_line in complete_lines:
            state.line_no += 1
            line_offset = state.next_line_offset
            state.next_line_offset += len(raw_line) + 1
            for ev in self._build_line_events(
                state=state,
                line_no=state.line_no,
                line_byte_offset=line_offset,
                raw_line_bytes=raw_line,
            ):
                emitted.append(self._emit_unlocked(ev))
        return emitted

    def _poll_zst_jsonl_unlocked(self, state: _FileTailState) -> list[dict[str, Any]]:
        emitted: list[dict[str, Any]] = []
        if zstd is None:
            return emitted
        sig = _stat_sig(state.path)
        if not sig[0] or sig == state.zst_sig:
            return emitted

        if state.inode != 0 and sig[1] != state.inode:
            state.generation += 1
            state.rotations += 1
            state.line_no = 0
            state.next_line_offset = 0
        state.inode = sig[1]
        state.zst_sig = sig

        dctx = zstd.ZstdDecompressor()
        with state.path.open("rb") as raw_fh, dctx.stream_reader(raw_fh) as reader:
            raw_bytes = reader.read()

        state.byte_offset = len(raw_bytes)
        parts = raw_bytes.split(b"\n")
        complete_lines = parts[:-1]
        state.partial_buf = parts[-1]

        if len(complete_lines) < state.line_no:
            state.generation += 1
            state.rotations += 1
            state.line_no = 0
            state.next_line_offset = 0

        running_offset = 0
        for idx, raw_line in enumerate(complete_lines, 1):
            line_offset = running_offset
            running_offset += len(raw_line) + 1
            if idx <= state.line_no:
                continue
            state.line_no = idx
            state.next_line_offset = running_offset
            for ev in self._build_line_events(
                state=state,
                line_no=idx,
                line_byte_offset=line_offset,
                raw_line_bytes=raw_line,
            ):
                emitted.append(self._emit_unlocked(ev))
        return emitted

    def _poll_board_unlocked(self) -> list[dict[str, Any]]:
        emitted: list[dict[str, Any]] = []
        if not self.include_board:
            return emitted

        board_path = self.teamup_dir / "board.sqlite"
        if not board_path.is_file():
            return emitted

        wal_path = Path(f"{board_path}-wal")
        sig = (_stat_sig(board_path), _stat_sig(wal_path))
        if sig == self._board_sig:
            return emitted

        mem = _backup_sqlite_to_memory(board_path)
        try:
            self._board_sig = sig
            self._board_backups_completed += 1
            tables = {
                str(r[0])
                for r in mem.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }

            if "messages" in tables:
                rows = mem.execute("SELECT * FROM messages ORDER BY id ASC").fetchall()
                self._last_board_counts["messagesCount"] = len(rows)
                for r in rows:
                    row_d = dict(r)
                    msg_id = int(row_d["id"])
                    if msg_id in self._seen_message_ids:
                        continue
                    self._seen_message_ids.add(msg_id)
                    refs_parsed: Any = row_d.get("refs")
                    if isinstance(refs_parsed, str):
                        try:
                            refs_parsed = json.loads(refs_parsed)
                        except json.JSONDecodeError:
                            pass
                    emitted.append(
                        self._emit_unlocked(
                            {
                                "event_id": f"board:message:{msg_id}",
                                "event_type": "board_message",
                                "source": "board_sqlite",
                                "source_file": str(board_path),
                                "kind": str(row_d.get("kind") or "note"),
                                "ts_utc": row_d.get("ts"),
                                "text": str(row_d.get("body") or ""),
                                "payload": {**row_d, "refs": refs_parsed},
                                "opaque_blobs": [],
                            }
                        )
                    )

            if "findings" in tables:
                rows = mem.execute("SELECT * FROM findings ORDER BY id ASC").fetchall()
                self._last_board_counts["findingsCount"] = len(rows)
                for r in rows:
                    row_d = dict(r)
                    fid = int(row_d["id"])
                    rev = int(row_d.get("revision") or 0)
                    state_str = str(row_d.get("state") or "open")
                    updated = str(row_d.get("updated_ts") or "")
                    fingerprint = (rev, state_str, row_d.get("fixer"), updated)
                    if self._seen_finding_states.get(fid) == fingerprint:
                        continue
                    self._seen_finding_states[fid] = fingerprint
                    emitted.append(
                        self._emit_unlocked(
                            {
                                "event_id": f"board:finding:{fid}:r{rev}:{state_str}",
                                "event_type": "board_finding",
                                "source": "board_sqlite",
                                "source_file": str(board_path),
                                "kind": "finding",
                                "ts_utc": updated or row_d.get("created_ts"),
                                "text": str(row_d.get("body") or ""),
                                "payload": {
                                    **row_d,
                                    "proof_mode": "inspect_only",
                                    "proof_executable": False,
                                },
                                "opaque_blobs": [],
                            }
                        )
                    )

            if "trace_anchors" in tables:
                rows = mem.execute(
                    "SELECT * FROM trace_anchors ORDER BY created_at ASC, anchor_id ASC"
                ).fetchall()
                self._last_board_counts["traceAnchorsCount"] = len(rows)
                for r in rows:
                    row_d = dict(r)
                    aid = str(row_d.get("anchor_id") or "")
                    if not aid or aid in self._seen_anchor_ids:
                        continue
                    self._seen_anchor_ids.add(aid)
                    emitted.append(
                        self._emit_unlocked(
                            {
                                "event_id": f"board:anchor:{aid}",
                                "event_type": "anchor_pinned",
                                "source": "board_sqlite",
                                "source_file": str(board_path),
                                "kind": "trace_anchor",
                                "ts_utc": row_d.get("created_at"),
                                "text": str(row_d.get("quoted_excerpt") or ""),
                                "payload": row_d,
                                "opaque_blobs": [],
                            }
                        )
                    )

            if "team_participants" in tables:
                rows = mem.execute(
                    "SELECT * FROM team_participants ORDER BY updated_at ASC, participant_id ASC"
                ).fetchall()
                self._last_board_counts["participantsCount"] = len(rows)
                for r in rows:
                    row_d = dict(r)
                    pid = str(row_d.get("participant_id") or "")
                    status = str(row_d.get("status") or "")
                    updated = str(row_d.get("updated_at") or "")
                    sid = row_d.get("provider_session_id")
                    fp = (status, updated, str(sid) if sid is not None else None)
                    if not pid or self._seen_participant_states.get(pid) == fp:
                        continue
                    self._seen_participant_states[pid] = fp
                    emitted.append(
                        self._emit_unlocked(
                            {
                                "event_id": f"board:participant:{pid}:{status}:{updated}",
                                "event_type": "participant_status",
                                "source": "board_sqlite",
                                "source_file": str(board_path),
                                "kind": "participant_status",
                                "ts_utc": updated,
                                "text": f"{pid}: {status}",
                                "payload": row_d,
                                "opaque_blobs": [],
                            }
                        )
                    )
        finally:
            mem.close()

        return emitted

    def poll(self) -> list[dict[str, Any]]:
        """Scan all active runs, pass-through journals, and board.sqlite for new events."""
        with self._lock:
            emitted: list[dict[str, Any]] = []

            for launch_name, attempt_idx, rpath in self._discover_run_files():
                key = str(rpath.resolve())
                state = self._file_states.get(key)
                if state is None:
                    state = _FileTailState(
                        path=rpath.resolve(),
                        source_kind="run_events",
                        launch_name=launch_name,
                        attempt_index=attempt_idx,
                    )
                    self._file_states[key] = state
                if rpath.suffix == ".zst" or rpath.name.endswith(".jsonl.zst"):
                    emitted.extend(self._poll_zst_jsonl_unlocked(state))
                else:
                    emitted.extend(self._poll_plain_jsonl_unlocked(state))

            for jpath in self._discover_journal_files():
                key = str(jpath)
                state = self._file_states.get(key)
                if state is None:
                    state = _FileTailState(
                        path=jpath,
                        source_kind="passthrough_journal",
                    )
                    self._file_states[key] = state
                emitted.extend(self._poll_plain_jsonl_unlocked(state))

            emitted.extend(self._poll_board_unlocked())
            return emitted

    def events_since(self, since_seq: int = 0, *, poll_first: bool = True) -> list[dict[str, Any]]:
        """Return monotonic events with cursor_seq > since_seq for seamless reconnect resume."""
        if poll_first:
            self.poll()
        floor = int(since_seq)
        with self._lock:
            return [ev for ev in self._events if int(ev.get("cursor_seq") or 0) > floor]

    def snapshot_state(self, *, poll_first: bool = True) -> dict[str, Any]:
        """Return current tailer offsets, inodes, cursor high-water mark, and board counts."""
        if poll_first:
            self.poll()
        with self._lock:
            by_source = Counter(str(ev.get("source") or "unknown") for ev in self._events)
            by_kind = Counter(str(ev.get("kind") or "unknown") for ev in self._events)
            opaque_total = sum(len(ev.get("opaque_blobs") or []) for ev in self._events)

            tracked: dict[str, dict[str, Any]] = {}
            for key, st in sorted(self._file_states.items()):
                try:
                    rel = str(st.path.relative_to(self.teamup_dir))
                except ValueError:
                    rel = st.path.name
                tracked[rel] = {
                    "path": key,
                    "sourceKind": st.source_kind,
                    "inode": st.inode,
                    "byteOffset": st.byte_offset,
                    "lineNo": st.line_no,
                    "pendingBytes": len(st.partial_buf),
                    "generation": st.generation,
                    "rotations": st.rotations,
                }

            board_path = self.teamup_dir / "board.sqlite"
            return {
                "ok": True,
                "rootDir": str(self.teamup_dir),
                "journalDir": str(self.journal_dir) if self.journal_dir else None,
                "cursorSeq": self._cursor_seq,
                "totalEvents": len(self._events),
                "eventsBySource": dict(by_source),
                "eventsByKind": dict(by_kind),
                "opaqueBlobsPreserved": opaque_total,
                "trackedFiles": tracked,
                "board": {
                    "exists": board_path.is_file(),
                    "backupsCompleted": self._board_backups_completed,
                    **self._last_board_counts,
                },
            }

    def verify_archive_parity(self) -> dict[str, Any]:
        """Compare observed live events 1-to-1 against a fresh full on-disk archive replay."""
        self.poll()

        # Perform a completely independent from-scratch read of all on-disk files and board.sqlite.
        fresh = LiveRunTailer(
            self.teamup_dir,
            journal_dir=self.journal_dir,
            include_board=self.include_board,
        )
        fresh.poll()

        with self._lock:
            current_gen_by_file = {k: st.generation for k, st in self._file_states.items()}
            pending_files = [
                str(st.path)
                for st in self._file_states.values()
                if len(st.partial_buf) > 0
            ]
            rotations_detected = sum(st.rotations for st in self._file_states.values())

            live_line_events: list[dict[str, Any]] = []
            live_board_msgs: set[str] = set()
            live_board_anchors: set[str] = set()
            live_latest_findings: dict[int, tuple[int, str]] = {}

            for ev in self._events:
                src = ev.get("source")
                if src in ("run_events", "passthrough_journal"):
                    sf = str(ev.get("source_file") or "")
                    if ev.get("generation") == current_gen_by_file.get(sf, 0):
                        live_line_events.append(ev)
                elif src == "board_sqlite":
                    et = ev.get("event_type")
                    if et == "board_message":
                        live_board_msgs.add(str(ev["event_id"]))
                    elif et == "anchor_pinned":
                        live_board_anchors.add(str(ev["event_id"]))
                    elif et == "board_finding":
                        p = ev.get("payload") or {}
                        if "id" in p:
                            live_latest_findings[int(p["id"])] = (
                                int(p.get("revision") or 0),
                                str(p.get("state") or "open"),
                            )

        archive_line_events: list[dict[str, Any]] = []
        archive_board_msgs: set[str] = set()
        archive_board_anchors: set[str] = set()
        archive_latest_findings: dict[int, tuple[int, str]] = {}

        for ev in fresh._events:
            src = ev.get("source")
            if src in ("run_events", "passthrough_journal"):
                archive_line_events.append(ev)
            elif src == "board_sqlite":
                et = ev.get("event_type")
                if et == "board_message":
                    archive_board_msgs.add(str(ev["event_id"]))
                elif et == "anchor_pinned":
                    archive_board_anchors.add(str(ev["event_id"]))
                elif et == "board_finding":
                    p = ev.get("payload") or {}
                    if "id" in p:
                        archive_latest_findings[int(p["id"])] = (
                            int(p.get("revision") or 0),
                            str(p.get("state") or "open"),
                        )

        live_ids = [str(e["event_id"]) for e in live_line_events]
        archive_ids = [str(e["event_id"]) for e in archive_line_events]
        live_id_set = set(live_ids)
        archive_id_set = set(archive_ids)
        duplicate_live_ids = sorted(k for k, c in Counter(live_ids).items() if c > 1)

        live_digests = {str(e["event_id"]): str(e.get("raw_line_sha256") or "") for e in live_line_events}
        archive_digests = {str(e["event_id"]): str(e.get("raw_line_sha256") or "") for e in archive_line_events}
        digest_mismatches = sorted(
            eid
            for eid in (live_id_set & archive_id_set)
            if live_digests.get(eid) != archive_digests.get(eid)
        )

        def _blob_counter(events: list[dict[str, Any]]) -> Counter[tuple[str, str, str]]:
            c: Counter[tuple[str, str, str]] = Counter()
            for ev in events:
                eid = str(ev["event_id"])
                for b in ev.get("opaque_blobs") or []:
                    c[(eid, str(b.get("field") or ""), str(b.get("sha256") or ""))] += 1
            return c

        live_blobs = _blob_counter(live_line_events)
        archive_blobs = _blob_counter(archive_line_events)
        blob_parity = live_blobs == archive_blobs
        missing_blobs = [
            {"eventId": k[0], "field": k[1], "sha256": k[2]}
            for k in sorted((archive_blobs - live_blobs).keys())
        ]
        extra_blobs = [
            {"eventId": k[0], "field": k[1], "sha256": k[2]}
            for k in sorted((live_blobs - archive_blobs).keys())
        ]

        board_ok = (
            live_board_msgs == archive_board_msgs
            and live_board_anchors == archive_board_anchors
            and live_latest_findings == archive_latest_findings
        )

        missing_ids = sorted(archive_id_set - live_id_set)
        extra_ids = sorted(live_id_set - archive_id_set)

        # Cross-check live run_events directly against the canonical batch teamupDecoder!
        live_run_events = [e for e in live_line_events if e.get("source") == "run_events"]
        live_run_by_id = {str(e["event_id"]): e for e in live_run_events}
        decoder_run_by_id: dict[str, dict[str, Any]] = {}
        launches_checked = 0
        runs_dir = self.teamup_dir / "runs"
        if runs_dir.is_dir():
            for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_dir():
                    continue
                if not ((entry / "events.jsonl").is_file() or (entry / "events.jsonl.zst").is_file()):
                    continue
                launches_checked += 1
                dec = teamupDecoder.decode_teamup_launch(entry)
                for dev in dec.get("events") or []:
                    decoder_run_by_id[str(dev["event_id"])] = dev

        decoder_missing_from_live = sorted(set(decoder_run_by_id.keys()) - set(live_run_by_id.keys()))
        decoder_extra_in_live = sorted(set(live_run_by_id.keys()) - set(decoder_run_by_id.keys()))
        classification_diffs: list[dict[str, Any]] = []
        for shared_id in sorted(set(live_run_by_id.keys()) & set(decoder_run_by_id.keys())):
            lev = live_run_by_id[shared_id]
            dev = decoder_run_by_id[shared_id]
            if (lev.get("role"), lev.get("kind")) != (dev.get("role"), dev.get("kind")):
                classification_diffs.append(
                    {
                        "eventId": shared_id,
                        "live": {"role": lev.get("role"), "kind": lev.get("kind")},
                        "decoder": {"role": dev.get("role"), "kind": dev.get("kind")},
                    }
                )
        decoder_parity_ok = (
            not decoder_missing_from_live
            and not decoder_extra_in_live
            and not classification_diffs
        )

        exact_match = (
            len(live_ids) == len(archive_ids)
            and not duplicate_live_ids
            and not missing_ids
            and not extra_ids
            and not digest_mismatches
            and blob_parity
            and board_ok
            and decoder_parity_ok
        )

        return {
            "ok": exact_match,
            "exactMatch": exact_match,
            "liveEventCount": len(live_ids) + len(live_board_msgs) + len(live_board_anchors) + len(live_latest_findings),
            "archiveEventCount": len(archive_ids) + len(archive_board_msgs) + len(archive_board_anchors) + len(archive_latest_findings),
            "liveLineEventCount": len(live_ids),
            "archiveLineEventCount": len(archive_ids),
            "duplicateLiveEventIds": duplicate_live_ids,
            "missingEventIds": missing_ids,
            "extraEventIds": extra_ids,
            "lineDigestMismatches": digest_mismatches,
            "liveOpaqueBlobCount": sum(live_blobs.values()),
            "archiveOpaqueBlobCount": sum(archive_blobs.values()),
            "opaqueBlobHashParity": blob_parity,
            "missingOpaqueBlobs": missing_blobs,
            "extraOpaqueBlobs": extra_blobs,
            "rotationsDetected": rotations_detected,
            "pendingPartialFiles": pending_files,
            "decoderParity": {
                "ok": decoder_parity_ok,
                "launchesChecked": launches_checked,
                "liveRunEvents": len(live_run_by_id),
                "decoderRunEvents": len(decoder_run_by_id),
                "missingFromLive": decoder_missing_from_live,
                "extraInLive": decoder_extra_in_live,
                "classificationDiffs": classification_diffs,
            },
            "boardParity": {
                "ok": board_ok,
                "liveMessages": len(live_board_msgs),
                "archiveMessages": len(archive_board_msgs),
                "liveFindings": len(live_latest_findings),
                "archiveFindings": len(archive_latest_findings),
                "liveAnchors": len(live_board_anchors),
                "archiveAnchors": len(archive_board_anchors),
            },
        }
