"""Skydive (com.openai.sky.dive) and Skysight (com.openai.sky.CUAService) lossless readers.

Reads:
  1. Sealed lake snapshots (`lake/raw/<snap>/macLive/skydiveTasks/*`, `macLive/skydiveActivity.sqlite`,
     `macTelemetry/skysightSegments/*`, `macTelemetry/skydiveApprovals/*`, `macTelemetry/skysightSettings.json`,
     `macTelemetry/skydivePreferences.plist`).
  2. Live macOS stores when `include_live=True` (strictly read-only SQLite `mode=ro` + `PRAGMA query_only=ON`,
     never using `immutable=1` on live WAL databases so uncommitted WAL frames are never missed).

Trace-integrity & data-sovereignty guarantees (`INV-01`..`INV-06`):
  - Every `tasks.record` row is emitted, including all `hidden: true` tasks (never filtered out by default).
  - Every `history_items.record` row is emitted once per `(account, id, revision, raw_sha256)` with
    complete `task_ids` relationships, exact `expires_at` timestamps, and 100% verbatim opaque `ciphertext`
    (never stripped or replaced with a length-only placeholder) or plaintext `text` for `user_text` rows.
  - Every `files` row (including unreferenced files) preserves verbatim `ciphertext` and all task/item refs.
  - Every `Skysight` JSONL line is keyed on `(segment_id, line_no, byte_offset, raw_sha256)` so colliding
    native event IDs never silently drop events, and `suppressedEventCount` metadata is recorded verbatim.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import plistlib
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import EventWriter, HOME, LAKE_RAW, ROOT, eid, js, lake_rel, list_snapshots, to_ts

SKYDIVE_APP_SUPPORT = Path(HOME) / "Library" / "Application Support" / "com.openai.sky.dive"
SKYDIVE_GROUP_DIR = Path(HOME) / "Library" / "Group Containers" / "2DC432GLL2.com.openai.sky.Skydive"
CUA_GROUP_DIR = Path(HOME) / "Library" / "Group Containers" / "2DC432GLL2.com.openai.sky.CUAService"
SKYSIGHT_SETTINGS_PATH = Path(HOME) / ".codex" / "skysight" / "settings.json"
SKYDIVE_PREFS_PATH = Path(HOME) / "Library" / "Preferences" / "com.openai.sky.dive.plist"

_ACCOUNT_HASH_RE = re.compile(r"Tasks(?:__|/)([0-9a-fA-F]{16,128})(?:__|/)primary\.sqlite3$")
_HISTORY_KIND_MAP: dict[str, tuple[str, str]] = {
    "reasoning": ("assistant", "thinking"),
    "command": ("assistant", "tool_call"),
    "command_result": ("tool", "tool_result"),
    "user_text": ("user", "message"),
}


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_str(val: str) -> str:
    return _sha256_bytes(val.encode("utf-8", "surrogatepass"))


def _clean_utf8(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val)
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace").decode("utf-8")


def _extract_account_id(path: str) -> str:
    m = _ACCOUNT_HASH_RE.search(path.replace("\\", "/"))
    if m:
        return m.group(1).lower()
    parent = Path(path).parent.name
    if re.fullmatch(r"[0-9a-fA-F]{16,128}", parent):
        return parent.lower()
    return "default"


def _normalize_lake_path(raw_path: str, root: str | None = None) -> str:
    lake_root = os.path.abspath(os.path.join(root or ROOT, "lake"))
    abs_p = os.path.abspath(raw_path)
    if abs_p.startswith(lake_root + os.sep) or abs_p == lake_root:
        return lake_rel(abs_p, root=root)
    return raw_path


def open_sqlite_readonly(db_path: Path | str, *, is_sealed_snapshot: bool = False) -> sqlite3.Connection:
    """Open SQLite read-only. Never uses immutable=1 on live WAL databases."""
    p = Path(db_path)
    encoded = quote(str(p), safe="/:")
    if is_sealed_snapshot:
        # Sealed lake snapshots are chmod 0444 / chflags uchg with WAL already merged out.
        try:
            con = sqlite3.connect(f"file:{encoded}?mode=ro&immutable=1", uri=True, timeout=5.0)
        except sqlite3.OperationalError:
            con = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, timeout=5.0)
    else:
        con = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, timeout=5.0)
    con.execute("PRAGMA query_only = ON")
    con.execute("PRAGMA busy_timeout = 3000")
    return con


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _decode_blob_json(raw: bytes | str) -> tuple[str, dict[str, Any] | None, str]:
    raw_bytes = raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8", "surrogatepass")
    sha = _sha256_bytes(bytes(raw_bytes))
    text = bytes(raw_bytes).decode("utf-8", "replace")
    try:
        parsed = json.loads(text)
        return text, parsed if isinstance(parsed, dict) else None, sha
    except json.JSONDecodeError:
        return text, None, sha


def read_skydive_primary_db(
    db_path: Path | str,
    *,
    is_sealed_snapshot: bool = False,
    root: str | None = None,
) -> dict[str, Any]:
    """Read a Skydive primary.sqlite3 losslessly into structured events + stats."""
    p = Path(db_path)
    account = _extract_account_id(str(p))
    rel_path = _normalize_lake_path(str(p), root=root)
    con = open_sqlite_readonly(p, is_sealed_snapshot=is_sealed_snapshot)

    events: list[dict[str, Any]] = []
    stats: dict[str, Any] = {
        "account": account,
        "tasks": 0,
        "hiddenTasks": 0,
        "visibleTasks": 0,
        "historyItems": 0,
        "sealedHistoryItems": 0,
        "plaintextHistoryItems": 0,
        "historyTaskLinks": 0,
        "unlinkedHistoryItems": 0,
        "multiTaskHistoryItems": 0,
        "files": 0,
        "fileTaskRefs": 0,
        "fileItemRefs": 0,
        "unreferencedFiles": 0,
    }

    try:
        # 1. File references (task + item)
        file_task_map: dict[str, list[int]] = {}
        if _table_exists(con, "file_task_refs"):
            for fid, tid in con.execute("SELECT file_id, task_id FROM file_task_refs ORDER BY file_id, task_id"):
                file_task_map.setdefault(str(fid), []).append(int(tid))
                stats["fileTaskRefs"] += 1

        file_item_map: dict[str, list[str]] = {}
        if _table_exists(con, "file_item_refs"):
            for fid, iid in con.execute("SELECT file_id, item_id FROM file_item_refs ORDER BY file_id, item_id"):
                file_item_map.setdefault(str(fid), []).append(str(iid))
                stats["fileItemRefs"] += 1

        # 2. Tasks (plaintext UTF-8 JSON in `record` BLOB)
        task_session_id = f"skydive:{account}:tasks"
        if _table_exists(con, "tasks"):
            for tid, raw_rec, wire_bytes in con.execute("SELECT id, record, wire_bytes FROM tasks ORDER BY id"):
                raw_text, parsed, raw_sha = _decode_blob_json(raw_rec)
                obj = parsed or {}
                hidden = bool(obj.get("hidden", False))
                source = str(obj.get("source") or "")
                title = _clean_utf8(obj.get("title") or "") or ""
                request = _clean_utf8(obj.get("request") or "") or ""
                state = str(obj.get("state") or "")
                created = obj.get("created")
                stats["tasks"] += 1
                if hidden:
                    stats["hiddenTasks"] += 1
                else:
                    stats["visibleTasks"] += 1

                content = {
                    "recordKind": "task",
                    "taskId": int(tid),
                    "wireBytes": int(wire_bytes or 0),
                    "parsed": obj,
                    "rawJson": raw_text,
                    "rawSha256": raw_sha,
                    "provenance": "recorded_by_skydive",
                }
                flags = {
                    "skydive_record": "task",
                    "hidden": hidden,
                    "source": source,
                    "state": state,
                    "voice": source == "spoken_summary",
                }
                events.append(
                    {
                        "event_id": eid("skydive", account, "task", tid, raw_sha),
                        "product": "skydive",
                        "client": "desktop",
                        "account": account,
                        "host": "mac",
                        "session_id": task_session_id,
                        "session_title": f"Skydive Tasks ({account[:8]})",
                        "parent_session_id": None,
                        "is_subagent": False,
                        "native_id": f"task:{tid}",
                        "parent_native_id": str(obj.get("origin_item_id")) if obj.get("origin_item_id") else None,
                        "on_main_path": True,
                        "ts_utc": to_ts(created),
                        "role": "user",
                        "kind": "message",
                        "model": "skydive",
                        "text": request or title,
                        "content_json": js(content),
                        "attachments": None,
                        "source_flags": js(flags),
                        "cwd": None,
                        "git_branch": None,
                        "lake_path": rel_path,
                        "locator": f"tasks/id={tid}/record",
                    }
                )

        # 3. History items (one canonical event per account + id + revision + raw_sha256)
        hist_session_id = f"skydive:{account}:history"
        if _table_exists(con, "history_items"):
            for hid, kind, created, expires_at, rev, raw_rec in con.execute(
                "SELECT id, kind, created, expires_at, revision, record FROM history_items ORDER BY created, id"
            ):
                raw_text, parsed, raw_sha = _decode_blob_json(raw_rec)
                obj = parsed or {}
                task_ids = [int(x) for x in (obj.get("task_ids") or []) if isinstance(x, int) or str(x).isdigit()]
                ciphertext = obj.get("ciphertext")
                plain_text = obj.get("text")
                has_cipher = isinstance(ciphertext, str) and len(ciphertext) > 0
                stats["historyItems"] += 1
                if has_cipher:
                    stats["sealedHistoryItems"] += 1
                else:
                    stats["plaintextHistoryItems"] += 1
                if not task_ids:
                    stats["unlinkedHistoryItems"] += 1
                else:
                    stats["historyTaskLinks"] += len(task_ids)
                    if len(task_ids) > 1:
                        stats["multiTaskHistoryItems"] += 1

                role, ev_kind = _HISTORY_KIND_MAP.get(str(kind), ("meta", "meta"))
                ttl_hours = (
                    round((float(expires_at) - float(created)) / 3600.0, 2)
                    if created is not None and expires_at is not None
                    else None
                )
                opaque_blobs: list[dict[str, Any]] = []
                if has_cipher:
                    c_bytes = ciphertext.encode("utf-8", "surrogatepass")
                    opaque_blobs.append(
                        {
                            "field": "ciphertext",
                            "path": "ciphertext",
                            "value": ciphertext,
                            "chars": len(ciphertext),
                            "byte_count": len(c_bytes),
                            "sha256": _sha256_bytes(c_bytes),
                        }
                    )

                content = {
                    "recordKind": "history_item",
                    "itemId": str(hid),
                    "skydiveKind": str(kind),
                    "revision": int(rev or 0),
                    "created": created,
                    "expiresAt": expires_at,
                    "ttlHours": ttl_hours,
                    "taskIds": task_ids,
                    "sealed": has_cipher,
                    "ciphertext": ciphertext if has_cipher else None,
                    "ciphertextSha256": opaque_blobs[0]["sha256"] if opaque_blobs else None,
                    "opaqueBlobs": opaque_blobs,
                    "text": _clean_utf8(plain_text) if plain_text is not None else None,
                    "rawJson": raw_text,
                    "rawSha256": raw_sha,
                    "provenance": "recorded_by_skydive",
                }
                flags = {
                    "skydive_record": "history_item",
                    "skydive_kind": str(kind),
                    "sealed": has_cipher,
                    "unlinked": len(task_ids) == 0,
                    "multi_task": len(task_ids) > 1,
                    "ttl_hours": ttl_hours,
                }
                locator = (
                    f"history_items/id={hid}/revision={rev}/record#/ciphertext"
                    if has_cipher
                    else f"history_items/id={hid}/revision={rev}/record"
                )
                events.append(
                    {
                        "event_id": eid("skydive", account, "history_item", hid, rev, raw_sha),
                        "product": "skydive",
                        "client": "desktop",
                        "account": account,
                        "host": "mac",
                        "session_id": hist_session_id,
                        "session_title": f"Skydive History ({account[:8]})",
                        "parent_session_id": task_session_id,
                        "is_subagent": False,
                        "native_id": str(hid),
                        "parent_native_id": f"task:{task_ids[0]}" if task_ids else None,
                        "on_main_path": True,
                        "ts_utc": to_ts(created),
                        "role": role,
                        "kind": ev_kind,
                        "model": "skydive",
                        "text": _clean_utf8(plain_text) if plain_text is not None else "",
                        "content_json": js(content),
                        "attachments": None,
                        "source_flags": js(flags),
                        "cwd": None,
                        "git_branch": None,
                        "lake_path": rel_path,
                        "locator": locator,
                    }
                )

        # 4. Files (preserve all 127 including unreferenced files + verbatim ciphertext)
        meta_session_id = f"skydive:{account}:meta"
        if _table_exists(con, "files"):
            for fid, owner_tid, rev, ctxt, wire_bytes in con.execute(
                "SELECT id, owner_task_id, revision, ciphertext, wire_bytes FROM files ORDER BY id"
            ):
                fid_s = str(fid)
                ctxt_s = str(ctxt or "")
                c_sha = _sha256_str(ctxt_s)
                t_refs = file_task_map.get(fid_s, [])
                i_refs = file_item_map.get(fid_s, [])
                stats["files"] += 1
                if not t_refs and not i_refs:
                    stats["unreferencedFiles"] += 1

                content = {
                    "recordKind": "file",
                    "fileId": fid_s,
                    "ownerTaskId": owner_tid,
                    "revision": int(rev or 0),
                    "wireBytes": int(wire_bytes or 0),
                    "taskRefs": t_refs,
                    "itemRefs": i_refs,
                    "ciphertext": ctxt_s,
                    "ciphertextSha256": c_sha,
                    "opaqueBlobs": [
                        {
                            "field": "ciphertext",
                            "path": "ciphertext",
                            "value": ctxt_s,
                            "chars": len(ctxt_s),
                            "byte_count": len(ctxt_s.encode("utf-8", "surrogatepass")),
                            "sha256": c_sha,
                        }
                    ]
                    if ctxt_s
                    else [],
                    "provenance": "recorded_by_skydive",
                }
                events.append(
                    {
                        "event_id": eid("skydive", account, "file", fid_s, rev, c_sha),
                        "product": "skydive",
                        "client": "desktop",
                        "account": account,
                        "host": "mac",
                        "session_id": meta_session_id,
                        "session_title": f"Skydive Files & State ({account[:8]})",
                        "parent_session_id": task_session_id,
                        "is_subagent": False,
                        "native_id": f"file:{fid_s}",
                        "parent_native_id": f"task:{owner_tid}" if owner_tid is not None else None,
                        "on_main_path": True,
                        "ts_utc": None,
                        "role": "meta",
                        "kind": "meta",
                        "model": "skydive",
                        "text": f"Skydive sealed file {fid_s} (owner_task={owner_tid}, wire_bytes={wire_bytes})",
                        "content_json": js(content),
                        "attachments": None,
                        "source_flags": js({"skydive_record": "file", "sealed": bool(ctxt_s)}),
                        "cwd": None,
                        "git_branch": None,
                        "lake_path": rel_path,
                        "locator": f"files/id={fid_s}/revision={rev}/ciphertext",
                    }
                )

        # 5. Session, state, rtc_reservation, pending, history_blobs
        for tbl in ("history_session", "state", "rtc_reservation", "pending", "history_blobs"):
            if not _table_exists(con, tbl):
                continue
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{tbl}")')]
            for r_idx, row in enumerate(con.execute(f'SELECT * FROM "{tbl}"')):
                rec_dict: dict[str, Any] = {}
                for c_name, val in zip(cols, row):
                    if isinstance(val, (bytes, bytearray)):
                        rec_dict[c_name] = {
                            "encoding": "base64",
                            "bytes": len(val),
                            "sha256": _sha256_bytes(bytes(val)),
                            "data": base64.b64encode(bytes(val)).decode("ascii"),
                        }
                    else:
                        rec_dict[c_name] = val
                rec_sha = _sha256_str(json.dumps(rec_dict, sort_keys=True, default=str))
                ts_val = rec_dict.get("activity") or rec_dict.get("import_started")
                events.append(
                    {
                        "event_id": eid("skydive", account, tbl, r_idx, rec_sha),
                        "product": "skydive",
                        "client": "desktop",
                        "account": account,
                        "host": "mac",
                        "session_id": meta_session_id,
                        "session_title": f"Skydive Files & State ({account[:8]})",
                        "parent_session_id": task_session_id,
                        "is_subagent": False,
                        "native_id": f"{tbl}:{r_idx}",
                        "parent_native_id": None,
                        "on_main_path": True,
                        "ts_utc": to_ts(ts_val),
                        "role": "meta",
                        "kind": "meta",
                        "model": "skydive",
                        "text": f"Skydive {tbl} snapshot",
                        "content_json": js({"recordKind": tbl, "row": rec_dict, "rawSha256": rec_sha}),
                        "attachments": None,
                        "source_flags": js({"skydive_record": tbl}),
                        "cwd": None,
                        "git_branch": None,
                        "lake_path": rel_path,
                        "locator": f"{tbl}/row={r_idx}",
                    }
                )
    finally:
        con.close()

    return {"events": events, "stats": stats}


def read_skysight_segments_dir(
    segments_dir: Path | str,
    *,
    root: str | None = None,
) -> dict[str, Any]:
    """Read Skysight segments losslessly, keying on (segment, line_no, byte_offset, raw_sha256)."""
    base = Path(segments_dir)
    events: list[dict[str, Any]] = []
    stats = {
        "segments": 0,
        "events": 0,
        "suppressedEvents": 0,
        "malformedLines": 0,
    }
    if not base.is_dir():
        return {"events": events, "stats": stats}

    for seg_dir in sorted(base.iterdir()):
        if not seg_dir.is_dir() or seg_dir.name.startswith("."):
            continue
        seg_id = seg_dir.name
        stats["segments"] += 1

        md_path = seg_dir / "metadata.json"
        if md_path.is_file():
            raw_md = md_path.read_bytes()
            md_sha = _sha256_bytes(raw_md)
            try:
                md_obj = json.loads(raw_md.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                md_obj = {}
            suppressed = int(md_obj.get("suppressedEventCount") or 0)
            stats["suppressedEvents"] += suppressed
            events.append(
                {
                    "event_id": eid("skysight", seg_id, "metadata", md_sha),
                    "product": "skysight",
                    "client": "desktop",
                    "account": None,
                    "host": "mac",
                    "session_id": f"skysight:{seg_id}",
                    "session_title": f"Skysight Segment {seg_id}",
                    "parent_session_id": None,
                    "is_subagent": False,
                    "native_id": f"meta:{seg_id}",
                    "parent_native_id": None,
                    "on_main_path": True,
                    "ts_utc": to_ts(md_obj.get("startedAt")),
                    "role": "meta",
                    "kind": "meta",
                    "model": "skysight",
                    "text": f"Skysight segment {seg_id}: {md_obj.get('eventCount', 0)} events, {suppressed} suppressed",
                    "content_json": js(
                        {
                            "recordKind": "skysight_segment_metadata",
                            "segmentId": seg_id,
                            "metadata": md_obj,
                            "rawSha256": md_sha,
                            "provenance": "observed_on_this_mac",
                        }
                    ),
                    "attachments": None,
                    "source_flags": js(
                        {
                            "skysight_record": "segment_metadata",
                            "suppressed_count": suppressed,
                        }
                    ),
                    "cwd": None,
                    "git_branch": None,
                    "lake_path": _normalize_lake_path(str(md_path), root=root),
                    "locator": "metadata.json",
                }
            )

        ev_path = seg_dir / "events.jsonl"
        if not ev_path.is_file():
            continue
        rel_ev = _normalize_lake_path(str(ev_path), root=root)
        with ev_path.open("rb") as fh:
            line_no = 0
            while True:
                byte_offset = fh.tell()
                raw_line = fh.readline()
                if not raw_line:
                    break
                line_no += 1
                stripped = raw_line.strip()
                if not stripped:
                    continue
                raw_sha = _sha256_bytes(stripped)
                raw_text = stripped.decode("utf-8", "replace")
                try:
                    obj = json.loads(raw_text)
                except json.JSONDecodeError:
                    stats["malformedLines"] += 1
                    obj = {"_malformed": True, "raw": raw_text}
                if not isinstance(obj, dict):
                    obj = {"value": obj}
                stats["events"] += 1
                ev_kind_raw = str(obj.get("kind") or "unknown")
                app = obj.get("app") if isinstance(obj.get("app"), dict) else {}
                win = obj.get("window") if isinstance(obj.get("window"), dict) else {}
                app_name = str(app.get("name") or "")
                win_title = str(win.get("title") or "")
                summary_text = f"{ev_kind_raw} · {app_name}" + (f" ({win_title[:80]})" if win_title else "")

                events.append(
                    {
                        "event_id": eid("skysight", seg_id, line_no, byte_offset, raw_sha),
                        "product": "skysight",
                        "client": "desktop",
                        "account": None,
                        "host": "mac",
                        "session_id": f"skysight:{seg_id}",
                        "session_title": f"Skysight Segment {seg_id}",
                        "parent_session_id": None,
                        "is_subagent": False,
                        "native_id": f"{seg_id}:{line_no}:{obj.get('id', '')}",
                        "parent_native_id": None,
                        "on_main_path": True,
                        "ts_utc": to_ts(obj.get("timestamp")),
                        "role": "system",
                        "kind": "meta",
                        "model": "skysight",
                        "text": _clean_utf8(summary_text) or ev_kind_raw,
                        "content_json": js(
                            {
                                "recordKind": "skysight_event",
                                "segmentId": seg_id,
                                "lineNo": line_no,
                                "byteOffset": byte_offset,
                                "nativeEventId": obj.get("id"),
                                "event": obj,
                                "rawSha256": raw_sha,
                                "provenance": "observed_on_this_mac",
                            }
                        ),
                        "attachments": None,
                        "source_flags": js(
                            {
                                "skysight_kind": ev_kind_raw,
                                "app_bundle": app.get("bundleIdentifier"),
                                "app_name": app_name,
                            }
                        ),
                        "cwd": None,
                        "git_branch": None,
                        "lake_path": rel_ev,
                        "locator": f"L{line_no}@B{byte_offset}",
                    }
                )

    return {"events": events, "stats": stats}


def discover_skydive_sources(*, lake_raw: str | None = None, include_live: bool = True) -> dict[str, list[tuple[Path, bool]]]:
    """Return `(path, is_sealed_snapshot)` pairs newest-first across lake snapshots + live macOS stores."""
    raw_base = lake_raw or LAKE_RAW
    primary_dbs: list[tuple[Path, bool]] = []
    skysight_dirs: list[tuple[Path, bool]] = []
    seen_real: set[str] = set()

    for snap in reversed(list_snapshots(raw_base)):
        snap_root = Path(raw_base) / snap
        td = snap_root / "macLive" / "skydiveTasks"
        if td.is_dir():
            for p in sorted(td.glob("*primary.sqlite3")):
                real = os.path.realpath(p)
                if real not in seen_real:
                    seen_real.add(real)
                    primary_dbs.append((p, True))
        sd = snap_root / "macTelemetry" / "skysightSegments"
        if sd.is_dir():
            real = os.path.realpath(sd)
            if real not in seen_real:
                seen_real.add(real)
                skysight_dirs.append((sd, True))

    if include_live:
        tasks_dir = SKYDIVE_APP_SUPPORT / "Tasks"
        try:
            if tasks_dir.is_dir():
                for p in sorted(tasks_dir.glob("*/primary.sqlite3")):
                    real = os.path.realpath(p)
                    if real not in seen_real:
                        seen_real.add(real)
                        primary_dbs.append((p, False))
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EPERM):
                raise
        live_segs = CUA_GROUP_DIR / "Library" / "Caches" / "ComputerUse" / "Skysight" / "segments"
        try:
            if live_segs.is_dir():
                real = os.path.realpath(live_segs)
                if real not in seen_real:
                    seen_real.add(real)
                    skysight_dirs.append((live_segs, False))
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                skysight_dirs.append((live_segs, False))
            else:
                raise

    return {"primary_dbs": primary_dbs, "skysight_dirs": skysight_dirs}


def run(
    *,
    lake_raw: str | None = None,
    events_dir: str | None = None,
    include_live: bool = True,
    root: str | None = None,
) -> dict[str, Any]:
    """Ingest all discovered Skydive and Skysight sources into warehouse Parquet partitions."""
    sources = discover_skydive_sources(lake_raw=lake_raw, include_live=include_live)

    skydive_by_eid: dict[str, dict[str, Any]] = {}
    skydive_stats_total: dict[str, int] = {}
    for db_path, is_sealed in sources["primary_dbs"]:
        res = read_skydive_primary_db(db_path, is_sealed_snapshot=is_sealed, root=root)
        for ev in res["events"]:
            skydive_by_eid.setdefault(ev["event_id"], ev)
        for k, v in res["stats"].items():
            if isinstance(v, int):
                skydive_stats_total[k] = max(skydive_stats_total.get(k, 0), v)

    skysight_by_eid: dict[str, dict[str, Any]] = {}
    skysight_stats_total: dict[str, int] = {}
    permission_gaps: list[dict[str, str]] = []
    for seg_dir, is_sealed in sources["skysight_dirs"]:
        try:
            res = read_skysight_segments_dir(seg_dir, root=root)
        except OSError as exc:
            if not is_sealed and exc.errno in (errno.EACCES, errno.EPERM):
                permission_gaps.append(
                    {
                        "source": "macTelemetry/skysightSegments",
                        "path": str(seg_dir),
                        "error": str(exc),
                    }
                )
                print(
                    f"permission_gap macTelemetry/skysightSegments ({seg_dir}): {exc}",
                    file=sys.stderr,
                )
                continue
            raise
        for ev in res["events"]:
            skysight_by_eid.setdefault(ev["event_id"], ev)
        for k, v in res["stats"].items():
            if isinstance(v, int):
                skysight_stats_total[k] = max(skysight_stats_total.get(k, 0), v)

    def _write_partition(product: str, rows_map: dict[str, dict[str, Any]]) -> int:
        if not rows_map:
            return 0
        by_session: dict[str, list[dict[str, Any]]] = {}
        for ev in rows_map.values():
            by_session.setdefault(ev["session_id"], []).append(ev)
        writer = EventWriter(product, events_dir=events_dir, preserve_history=True)
        written = 0
        for sid, evs in sorted(by_session.items()):
            evs.sort(key=lambda r: (r["ts_utc"].timestamp() if r["ts_utc"] is not None else -1.0, r["native_id"] or "", r["event_id"]))
            for seq, ev in enumerate(evs):
                ev["seq"] = seq
                writer.add(**ev)
                written += 1
        writer.close()
        return written

    skydive_written = _write_partition("skydive", skydive_by_eid)
    skysight_written = _write_partition("skysight", skysight_by_eid)
    return {
        "skydiveEvents": skydive_written,
        "skysightEvents": skysight_written,
        "skydiveStats": skydive_stats_total,
        "skysightStats": skysight_stats_total,
        "primaryDbSources": len(sources["primary_dbs"]),
        "skysightDirSources": len(sources["skysight_dirs"]),
        "permissionGaps": permission_gaps,
    }


if __name__ == "__main__":
    summary = run()
    print(json.dumps(summary, indent=2))
