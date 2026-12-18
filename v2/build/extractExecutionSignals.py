"""Extract high-signal execution tables into `corpus.duckdb` for Checkpoint 1 training & Studio.

Tables produced (all deterministic and rebuildable from the lake + `events`):
  1. `codex_thread_turns`: authoritative per-turn `final_agent_item_id`, `final_agent_text`,
     and `final_agent_phase` from `codexThreadHistory.sqlite` across lake snapshots + live DB.
     Distinguishes Codex commentary from final answers (`phase == 'commentary'` vs `'final_answer'`).
  2. `code_edits`: pre-edit snapshots (`originalFile`) + `structuredPatch` from Claude Code /
     Cowork `toolUseResult`, and per-file `unified_diff` patches from Codex `patch_apply_end`.
  3. `parsed_checks`: executable test/build/typecheck/lint/gate checks parsed from Codex
     `exec_command_end` (`exit_code`) and Claude Code / Cowork `Bash` tool calls joined to
     `tool_result` via `is_error` (never dropping Claude rows lacking `exit_code == 0`),
     annotated with `fail_then_pass` recovery transitions.
  4. `claude_file_history`: file-edit version snapshots from lake `macLive/claudeFileHistory`
     and live `~/.claude/file-history`.
  5. `codex_runtime_logs`: structured runtime logs from lake `macLive/codexLogs.sqlite` and
     live `~/.codex/logs_2.sqlite`.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from typing import Any

import duckdb
import pyarrow as pa

HOME = os.path.expanduser("~")
DEFAULT_ROOT = os.environ.get("AICORPUS_ROOT", os.path.join(HOME, "data/aiCorpus"))
DEFAULT_LAKE_RAW = os.path.join(DEFAULT_ROOT, "lake/raw")

_SEGMENT_SPLIT_RE = re.compile(r"(?:&&|\|\||;|\n)")
_ENV_PREFIX_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S+)\s+)+")
_RUNNER_PREFIX_RE = re.compile(
    r"^(?:(?:env|time|timeout\s+\S+|nice(?:\s+-n\s+\S+)?|caffeinate(?:\s+-\w+)?|uv\s+run(?:\s+--\S+(?:\s+\S+)?)?|poetry\s+run|npx(?:\s+-y)?|pnpx|bunx)\s+)+"
)
_BIN_PATH_PREFIX = r"(?:\S*/)?(?:\.venv[^\s/]*/bin/)?"

_CHECK_SEGMENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "gate",
        re.compile(
            rf"^(?:{_BIN_PATH_PREFIX}(?:python3?(?:\.\d+)?\s+(?:-m\s+unittest\s+)?)?(?:\S*/)?(?:test_\w+Invariants\.py|w1_gates\.py|verifyWarehouse\.py|verifyArchiveIntegrity\.py|verifyRestoreDrill\.py)|teamup\s+integrity\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "test",
        re.compile(
            rf"^(?:{_BIN_PATH_PREFIX}(?:pytest|py\.test|vitest|jest|playwright\s+test|ctest)|{_BIN_PATH_PREFIX}python3?(?:\.\d+)?\s+-m\s+(?:pytest|unittest)\b|(?:cargo|go|bun|swift|deno)\s+test\b|(?:npm|pnpm|yarn)\s+(?:run\s+)?test\b|make\s+test\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "typecheck",
        re.compile(
            rf"^(?:{_BIN_PATH_PREFIX}(?:tsc|mypy|pyright|basedpyright)\b|{_BIN_PATH_PREFIX}python3?(?:\.\d+)?\s+-m\s+(?:mypy|pyright)\b|cargo\s+check\b|(?:npm|pnpm|yarn)\s+(?:run\s+)?type-?check\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "lint",
        re.compile(
            rf"^(?:{_BIN_PATH_PREFIX}(?:ruff\s+check|eslint|biome\s+check|flake8|pylint|shellcheck|gitleaks)\b|cargo\s+clippy\b|(?:npm|pnpm|yarn)\s+(?:run\s+)?lint\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "build",
        re.compile(
            rf"^(?:{_BIN_PATH_PREFIX}(?:vite\s+build|next\s+build|xcodebuild)\b|(?:cargo|go|swift)\s+build\b|(?:npm|pnpm|yarn)\s+(?:run\s+)?build\b)",
            re.IGNORECASE,
        ),
    ),
]

_NONZERO_EXIT_RE = re.compile(r"(?:^|\n)\s*Exit code\s+([1-9]\d*)\b")
_CODEX_EXIT_CODE_RE = re.compile(r"(?:^|\n)\s*(?:Process exited with code|Exit code:?)\s+(-?\d+)\b")


def classify_check_command(command: str) -> str | None:
    """Return check kind (`gate|test|typecheck|lint|build`) if any shell segment executes a check."""
    if not command or not command.strip():
        return None
    for raw_seg in _SEGMENT_SPLIT_RE.split(command):
        seg = raw_seg.strip()
        if not seg:
            continue
        seg = _ENV_PREFIX_RE.sub("", seg).strip()
        seg = _RUNNER_PREFIX_RE.sub("", seg).strip()
        seg = _ENV_PREFIX_RE.sub("", seg).strip()
        if not seg:
            continue
        for kind, rx in _CHECK_SEGMENT_PATTERNS:
            if rx.search(seg):
                return kind
    return None


def _open_sqlite_ro(path: str) -> tuple[sqlite3.Connection, str | None]:
    """Open a SQLite database read-only, supporting `chflags uchg` locked files safely."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return con, None
    except sqlite3.OperationalError:
        tmp_dir = tempfile.mkdtemp(prefix="tfi_sqro_")
        dst = os.path.join(tmp_dir, os.path.basename(path))
        shutil.copy2(path, dst)
        for suf in ("-wal", "-shm"):
            if os.path.exists(path + suf):
                try:
                    shutil.copy2(path + suf, dst + suf)
                except OSError:
                    pass
        con = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
        return con, tmp_dir


def _ms_to_dt(val: Any) -> datetime | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
        if num > 1e14:
            num /= 1e6
        elif num > 1e11:
            num /= 1e3
        return datetime.fromtimestamp(num, tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _extract_user_item_text(item_obj: dict[str, Any]) -> str:
    content = item_obj.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                t = c.get("text") or c.get("content")
                if isinstance(t, str) and t.strip():
                    parts.append(t)
            elif isinstance(c, str) and c.strip():
                parts.append(c)
        return "\n".join(parts)
    t = item_obj.get("text")
    return t if isinstance(t, str) else ""


def _discover_codex_thread_dbs(lake_raw: str, home: str) -> list[str]:
    found: list[str] = []
    if os.path.isdir(lake_raw):
        found.extend(sorted(glob.glob(os.path.join(lake_raw, "*", "*", "codexThreadHistory.sqlite"))))
        found.extend(sorted(glob.glob(os.path.join(lake_raw, "*", "codexThreadHistory.sqlite"))))
    live = os.path.join(home, ".codex", "thread_history_1.sqlite")
    if os.path.isfile(live):
        found.append(live)
    # Deduplicate preserving chronological order so later/live DBs win on ties.
    dedup: list[str] = []
    seen: set[str] = set()
    for p in found:
        rp = os.path.realpath(p)
        if rp not in seen:
            seen.add(rp)
            dedup.append(p)
    return dedup


def build_codex_thread_turns(
    con: duckdb.DuckDBPyConnection,
    *,
    lake_raw: str | None = None,
    home: str | None = None,
    db_paths: list[str] | None = None,
) -> int:
    """Ingest `codexThreadHistory.sqlite` snapshots into `codex_thread_turns`."""
    raw_dir = lake_raw if lake_raw is not None else DEFAULT_LAKE_RAW
    home_dir = home if home is not None else HOME
    paths = db_paths if db_paths is not None else _discover_codex_thread_dbs(raw_dir, home_dir)

    # Keep only the newest snapshot per host/origin (macLive vs fgBackstage vs live) to avoid
    # scanning 10 identical 3.7 GB daily copies when the latest snapshot is a strict superset,
    # while still merging distinct origins (macLive + fgBackstage + live) and earliest snapshot.
    selected: list[str] = []
    if db_paths is not None:
        selected = list(db_paths)
    else:
        by_bucket: dict[str, list[str]] = {}
        for p in paths:
            if "fgBackstage" in p:
                by_bucket.setdefault("fgBackstage", []).append(p)
            elif p.startswith(home_dir) and "/lake/raw/" not in p:
                by_bucket.setdefault("live", []).append(p)
            else:
                by_bucket.setdefault("macLive", []).append(p)
        for bucket, plist in by_bucket.items():
            # Take earliest + latest in each bucket so rotated threads are never lost.
            if len(plist) <= 2:
                selected.extend(plist)
            else:
                selected.append(plist[0])
                selected.append(plist[-1])

    best_turns: dict[tuple[str, str], dict[str, Any]] = {}

    for dbp in selected:
        if not os.path.isfile(dbp):
            continue
        tmp_dir = None
        try:
            sq, tmp_dir = _open_sqlite_ro(dbp)
            turns = sq.execute(
                """
                SELECT thread_id, turn_id, status, error_json, started_at, completed_at,
                       duration_ms, first_user_item_id, final_agent_item_id
                FROM thread_turns
                """
            ).fetchall()
            # Aggregate turn items in one streaming pass.
            turn_stats: dict[tuple[str, str], dict[str, Any]] = {}
            wanted_items: dict[tuple[str, str], dict[str, Any]] = {}
            for row in sq.execute(
                """
                SELECT thread_id, turn_id, item_id, item_type, item_json, rollout_ordinal
                FROM thread_items
                ORDER BY thread_id, turn_id, rollout_ordinal
                """
            ):
                tid, turn_id, iid, itype, ijson, _ord = row
                key = (tid, turn_id)
                st = turn_stats.get(key)
                if st is None:
                    st = {
                        "commentary_count": 0,
                        "final_answer_count": 0,
                        "tool_count": 0,
                        "reasoning_count": 0,
                        "item_count": 0,
                        "last_final_text": None,
                        "last_final_item_id": None,
                        "last_final_phase": None,
                        "user_text": None,
                    }
                    turn_stats[key] = st
                st["item_count"] += 1
                if itype == "reasoning":
                    st["reasoning_count"] += 1
                elif itype in ("commandExecution", "mcpToolCall", "fileChange", "dynamicToolCall", "collabAgentToolCall", "webSearch"):
                    st["tool_count"] += 1
                elif itype == "userMessage":
                    try:
                        obj = json.loads(ijson)
                    except (TypeError, ValueError):
                        obj = {}
                    utxt = _extract_user_item_text(obj)
                    if st["user_text"] is None and utxt:
                        st["user_text"] = utxt
                    wanted_items[(tid, iid)] = {"kind": "user", "text": utxt}
                elif itype == "agentMessage":
                    try:
                        obj = json.loads(ijson)
                    except (TypeError, ValueError):
                        obj = {}
                    phase = obj.get("phase")
                    atxt = obj.get("text") if isinstance(obj.get("text"), str) else ""
                    if phase == "commentary":
                        st["commentary_count"] += 1
                    elif phase == "final_answer":
                        st["final_answer_count"] += 1
                        st["last_final_text"] = atxt
                        st["last_final_item_id"] = iid
                        st["last_final_phase"] = "final_answer"
                    wanted_items[(tid, iid)] = {"kind": "agent", "text": atxt, "phase": phase}
            sq.close()

            for (
                tid,
                turn_id,
                status,
                error_json,
                started_at,
                completed_at,
                duration_ms,
                first_uid,
                final_aid,
            ) in turns:
                key = (tid, turn_id)
                st = turn_stats.get(key) or {
                    "commentary_count": 0,
                    "final_answer_count": 0,
                    "tool_count": 0,
                    "reasoning_count": 0,
                    "item_count": 0,
                    "last_final_text": None,
                    "last_final_item_id": None,
                    "last_final_phase": None,
                    "user_text": None,
                }
                user_rec = wanted_items.get((tid, first_uid)) if first_uid else None
                first_user_text = (user_rec["text"] if user_rec else None) or st["user_text"]

                # Resolve authoritative final answer: never promote commentary to final_answer.
                final_rec = wanted_items.get((tid, final_aid)) if final_aid else None
                final_text = None
                final_phase = None
                resolved_aid = final_aid
                if final_rec and final_rec.get("phase") != "commentary":
                    final_text = final_rec.get("text")
                    final_phase = final_rec.get("phase") or "legacy_final"
                elif st["last_final_text"] is not None:
                    final_text = st["last_final_text"]
                    final_phase = st["last_final_phase"]
                    resolved_aid = st["last_final_item_id"]

                rec = {
                    "thread_id": tid,
                    "turn_id": turn_id,
                    "status": status,
                    "error_json": error_json,
                    "started_at": _ms_to_dt(started_at),
                    "completed_at": _ms_to_dt(completed_at),
                    "duration_ms": int(duration_ms) if duration_ms is not None else None,
                    "first_user_item_id": first_uid,
                    "first_user_text": first_user_text,
                    "final_agent_item_id": resolved_aid,
                    "final_agent_text": final_text,
                    "final_agent_phase": final_phase,
                    "commentary_count": int(st["commentary_count"]),
                    "final_answer_count": int(st["final_answer_count"]),
                    "tool_count": int(st["tool_count"]),
                    "reasoning_count": int(st["reasoning_count"]),
                    "has_final_answer": bool(final_text and final_text.strip() and final_phase != "commentary"),
                    "source_path": dbp,
                    "_score": (
                        1 if (final_text and final_text.strip()) else 0,
                        int(st["item_count"]),
                        1 if status == "completed" else 0,
                        completed_at or 0,
                    ),
                }
                prev = best_turns.get(key)
                if prev is None or rec["_score"] >= prev["_score"]:
                    best_turns[key] = rec
        except Exception as exc:
            print(f"[extractExecutionSignals] WARN codexThreadHistory {dbp}: {exc}")
        finally:
            if tmp_dir and os.path.isdir(tmp_dir):
                shutil.rmtree(tmp_dir, ignore_errors=True)

    schema = pa.schema(
        [
            ("thread_id", pa.string()),
            ("turn_id", pa.string()),
            ("status", pa.string()),
            ("error_json", pa.large_string()),
            ("started_at", pa.timestamp("us", tz="UTC")),
            ("completed_at", pa.timestamp("us", tz="UTC")),
            ("duration_ms", pa.int64()),
            ("first_user_item_id", pa.string()),
            ("first_user_text", pa.large_string()),
            ("final_agent_item_id", pa.string()),
            ("final_agent_text", pa.large_string()),
            ("final_agent_phase", pa.string()),
            ("commentary_count", pa.int32()),
            ("final_answer_count", pa.int32()),
            ("tool_count", pa.int32()),
            ("reasoning_count", pa.int32()),
            ("has_final_answer", pa.bool_()),
            ("source_path", pa.string()),
        ]
    )
    rows = list(best_turns.values())
    cols = {f.name: [r.get(f.name) for r in rows] for f in schema}
    arrow_tbl = pa.table(cols, schema=schema)
    con.register("_codex_thread_turns_arrow", arrow_tbl)
    con.execute("DROP TABLE IF EXISTS codex_thread_turns")
    con.execute("CREATE TABLE codex_thread_turns AS SELECT * FROM _codex_thread_turns_arrow")
    con.unregister("_codex_thread_turns_arrow")
    return len(rows)


def build_code_edits(con: duckdb.DuckDBPyConnection) -> int:
    """Extract Claude `originalFile` pre-edit snapshots and Codex `patch_apply_end` diffs."""
    edits: list[dict[str, Any]] = []

    # 1. Claude Code / Cowork toolUseResult with originalFile or structuredPatch
    claude_rows = con.execute(
        """
        SELECT event_id, product, session_id, seq, ts_utc, cwd, content_json
        FROM events
        WHERE product IN ('claudeCode', 'cowork')
          AND content_json IS NOT NULL
          AND (content_json LIKE '%originalFile%' OR content_json LIKE '%structuredPatch%')
        """
    ).fetchall()
    for ev_id, prod, sid, seq, ts_utc, cwd, cj in claude_rows:
        try:
            obj = json.loads(cj)
        except (TypeError, ValueError):
            continue
        tur = obj.get("toolUseResult") if isinstance(obj, dict) else None
        if not isinstance(tur, dict):
            continue
        fpath = tur.get("filePath") or tur.get("file_path")
        orig = tur.get("originalFile")
        patch = tur.get("structuredPatch")
        if orig is None and patch is None:
            continue
        orig_str = orig if isinstance(orig, str) else (json.dumps(orig, ensure_ascii=False) if orig is not None else None)
        patch_str = (
            json.dumps(patch, ensure_ascii=False)
            if isinstance(patch, (list, dict))
            else (patch if isinstance(patch, str) else None)
        )
        edit_id = hashlib.sha1(f"{ev_id}\x1f{fpath or ''}\x1f0".encode()).hexdigest()[:24]
        edits.append(
            {
                "edit_id": edit_id,
                "event_id": ev_id,
                "product": prod,
                "session_id": sid,
                "seq": int(seq),
                "ts_utc": ts_utc,
                "file_path": str(fpath) if fpath else None,
                "edit_kind": str(tur.get("type") or "edit"),
                "success": True,
                "user_modified": bool(tur.get("userModified")) if tur.get("userModified") is not None else None,
                "original_chars": len(orig_str) if orig_str is not None else 0,
                "diff_chars": len(patch_str) if patch_str is not None else 0,
                "original_file": orig_str,
                "patch_text": patch_str,
                "cwd": cwd,
            }
        )

    # 2. Codex patch_apply_end per-file changes
    codex_rows = con.execute(
        """
        SELECT event_id, product, session_id, seq, ts_utc, cwd, content_json
        FROM events
        WHERE product = 'codex'
          AND json_extract_string(source_flags, '$.payload') = 'patch_apply_end'
          AND content_json IS NOT NULL
        """
    ).fetchall()
    for ev_id, prod, sid, seq, ts_utc, cwd, cj in codex_rows:
        try:
            obj = json.loads(cj)
        except (TypeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        success = obj.get("success")
        if success is None:
            success = obj.get("status") == "completed"
        changes = obj.get("changes")
        if isinstance(changes, dict) and changes:
            for idx, (fpath, ch) in enumerate(changes.items()):
                ch_obj = ch if isinstance(ch, dict) else {"raw": ch}
                ekind = str(ch_obj.get("type") or ("add" if "add" in ch_obj else "update"))
                diff_txt = ch_obj.get("unified_diff") or ch_obj.get("content")
                if diff_txt is None:
                    diff_txt = json.dumps(ch_obj, ensure_ascii=False)
                elif not isinstance(diff_txt, str):
                    diff_txt = json.dumps(diff_txt, ensure_ascii=False)
                edit_id = hashlib.sha1(f"{ev_id}\x1f{fpath}\x1f{idx}".encode()).hexdigest()[:24]
                edits.append(
                    {
                        "edit_id": edit_id,
                        "event_id": ev_id,
                        "product": prod,
                        "session_id": sid,
                        "seq": int(seq),
                        "ts_utc": ts_utc,
                        "file_path": str(fpath),
                        "edit_kind": ekind,
                        "success": bool(success),
                        "user_modified": None,
                        "original_chars": 0,
                        "diff_chars": len(diff_txt),
                        "original_file": None,
                        "patch_text": diff_txt,
                        "cwd": cwd,
                    }
                )
        else:
            raw_txt = json.dumps(obj, ensure_ascii=False)
            edit_id = hashlib.sha1(f"{ev_id}\x1f\x1f0".encode()).hexdigest()[:24]
            edits.append(
                {
                    "edit_id": edit_id,
                    "event_id": ev_id,
                    "product": prod,
                    "session_id": sid,
                    "seq": int(seq),
                    "ts_utc": ts_utc,
                    "file_path": None,
                    "edit_kind": "patch",
                    "success": bool(success),
                    "user_modified": None,
                    "original_chars": 0,
                    "diff_chars": len(raw_txt),
                    "original_file": None,
                    "patch_text": raw_txt,
                    "cwd": cwd,
                }
            )

    schema = pa.schema(
        [
            ("edit_id", pa.string()),
            ("event_id", pa.string()),
            ("product", pa.string()),
            ("session_id", pa.string()),
            ("seq", pa.int32()),
            ("ts_utc", pa.timestamp("us", tz="UTC")),
            ("file_path", pa.string()),
            ("edit_kind", pa.string()),
            ("success", pa.bool_()),
            ("user_modified", pa.bool_()),
            ("original_chars", pa.int32()),
            ("diff_chars", pa.int32()),
            ("original_file", pa.large_string()),
            ("patch_text", pa.large_string()),
            ("cwd", pa.string()),
        ]
    )
    cols = {f.name: [r.get(f.name) for r in edits] for f in schema}
    arrow_tbl = pa.table(cols, schema=schema)
    con.register("_code_edits_arrow", arrow_tbl)
    con.execute("DROP TABLE IF EXISTS code_edits")
    con.execute("CREATE TABLE code_edits AS SELECT * FROM _code_edits_arrow")
    con.unregister("_code_edits_arrow")
    return len(edits)


def _command_to_str(cmd: Any) -> str:
    if isinstance(cmd, str):
        return cmd
    if isinstance(cmd, list):
        parts = [str(x) for x in cmd if x is not None]
        # Strip leading `zsh -lc` / `bash -lc` wrapper for clean command matching.
        if len(parts) >= 3 and parts[1] in ("-lc", "-c") and any(s in parts[0] for s in ("sh", "zsh", "bash")):
            return parts[2]
        return " ".join(parts)
    return ""


def build_parsed_checks(con: duckdb.DuckDBPyConnection) -> int:
    """Parse verifiable test/build/typecheck/lint/gate checks across Codex and Claude Code/Cowork."""
    checks: list[dict[str, Any]] = []

    # 1. Codex exec_command_end (authoritative exit_code + command)
    seen_codex_calls: set[tuple[str, str]] = set()
    codex_execs = con.execute(
        """
        SELECT event_id, product, session_id, seq, ts_utc, cwd, content_json, text
        FROM events
        WHERE product = 'codex'
          AND json_extract_string(source_flags, '$.payload') = 'exec_command_end'
          AND content_json IS NOT NULL
        """
    ).fetchall()
    for ev_id, prod, sid, seq, ts_utc, cwd, cj, text in codex_execs:
        try:
            obj = json.loads(cj)
        except (TypeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("call_id"):
            seen_codex_calls.add((sid, str(obj["call_id"])))
        cmd_str = _command_to_str(obj.get("command"))
        ckind = classify_check_command(cmd_str)
        if not ckind:
            continue
        exit_code = obj.get("exit_code")
        if exit_code is None:
            continue
        try:
            ec = int(exit_code)
        except (TypeError, ValueError):
            continue
        passed = ec == 0
        out_txt = obj.get("aggregated_output") or obj.get("formatted_output") or text or ""
        if not isinstance(out_txt, str):
            out_txt = str(out_txt)
        check_id = hashlib.sha1(f"codex\x1f{ev_id}".encode()).hexdigest()[:24]
        checks.append(
            {
                "check_id": check_id,
                "event_id": ev_id,
                "call_event_id": ev_id,
                "product": prod,
                "session_id": sid,
                "seq": int(seq),
                "ts_utc": ts_utc,
                "check_kind": ckind,
                "command": cmd_str[:2000],
                "passed": passed,
                "exit_code": ec,
                "is_error": not passed,
                "cwd": obj.get("cwd") or cwd,
                "output_excerpt": out_txt[:1500],
                "fail_then_pass": False,
            }
        )

    # 1b. Codex exec / exec_command / shell_command tool_call -> function_call_output tool_result
    codex_pairs = con.execute(
        """
        WITH calls AS (
            SELECT event_id AS call_event_id, session_id, seq AS call_seq, ts_utc AS call_ts,
                   native_id, cwd, content_json AS call_json, text AS call_text
            FROM events
            WHERE product = 'codex'
              AND kind = 'tool_call'
              AND native_id IS NOT NULL
              AND json_extract_string(source_flags, '$.tool') IN ('exec', 'exec_command', 'shell_command', 'shell')
        ),
        results AS (
            SELECT event_id AS res_event_id, session_id, seq AS res_seq, ts_utc AS res_ts,
                   parent_native_id, text AS res_text, content_json AS res_json
            FROM events
            WHERE product = 'codex'
              AND kind = 'tool_result'
              AND parent_native_id IS NOT NULL
              AND json_extract_string(source_flags, '$.payload') = 'function_call_output'
        )
        SELECT r.res_event_id, c.call_event_id, c.session_id, r.res_seq, r.res_ts,
               c.native_id, c.cwd, c.call_json, c.call_text, r.res_text, r.res_json
        FROM calls c
        JOIN results r
          ON c.session_id = r.session_id AND c.native_id = r.parent_native_id
        """
    ).fetchall()
    for (
        res_eid,
        call_eid,
        sid,
        res_seq,
        res_ts,
        call_id,
        cwd,
        call_json,
        call_text,
        res_text,
        res_json,
    ) in codex_pairs:
        if (sid, call_id) in seen_codex_calls:
            continue
        cmd_str = ""
        cmd_cwd = cwd
        if call_json:
            try:
                co = json.loads(call_json)
                if isinstance(co, dict):
                    args = co.get("arguments")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = {}
                    if isinstance(args, dict):
                        cmd_str = _command_to_str(args.get("cmd") or args.get("command") or "")
                        cmd_cwd = args.get("workdir") or args.get("cwd") or cmd_cwd
            except (TypeError, ValueError):
                pass
        if not cmd_str and call_text and "\n" in call_text:
            try:
                args = json.loads(call_text.split("\n", 1)[1])
                if isinstance(args, dict):
                    cmd_str = _command_to_str(args.get("cmd") or args.get("command") or "")
                    cmd_cwd = args.get("workdir") or args.get("cwd") or cmd_cwd
            except ValueError:
                pass
        ckind = classify_check_command(cmd_str)
        if not ckind:
            continue
        ec = None
        rt = res_text or ""
        m_ec = _CODEX_EXIT_CODE_RE.search(rt)
        if m_ec:
            ec = int(m_ec.group(1))
        elif rt.lstrip().startswith("{"):
            try:
                ro = json.loads(rt)
                if isinstance(ro, dict):
                    meta = ro.get("metadata") if isinstance(ro.get("metadata"), dict) else ro
                    if meta.get("exit_code") is not None:
                        ec = int(meta["exit_code"])
            except (TypeError, ValueError):
                pass
        if ec is None:
            continue
        passed = ec == 0
        check_id = hashlib.sha1(f"codex_fco\x1f{res_eid}".encode()).hexdigest()[:24]
        checks.append(
            {
                "check_id": check_id,
                "event_id": res_eid,
                "call_event_id": call_eid,
                "product": "codex",
                "session_id": sid,
                "seq": int(res_seq),
                "ts_utc": res_ts,
                "check_kind": ckind,
                "command": cmd_str[:2000],
                "passed": passed,
                "exit_code": ec,
                "is_error": not passed,
                "cwd": cmd_cwd,
                "output_excerpt": rt[:1500],
                "fail_then_pass": False,
            }
        )

    # 2. Claude Code & Cowork Bash tool_call joined to tool_result by tool_use_id.
    # Uses `is_error` (NOT exit_code == 0, which drops 99.96% of passing Claude Bash runs).
    claude_pairs = con.execute(
        """
        WITH calls AS (
            SELECT event_id AS call_event_id, product, session_id, seq AS call_seq, ts_utc AS call_ts,
                   cwd, content_json AS call_json, text AS call_text,
                   json_extract_string(source_flags, '$.tool_use_id') AS tool_use_id
            FROM events
            WHERE product IN ('claudeCode', 'cowork')
              AND kind = 'tool_call'
              AND json_extract_string(source_flags, '$.tool') IN ('Bash', 'bash')
              AND json_extract_string(source_flags, '$.tool_use_id') IS NOT NULL
        ),
        results AS (
            SELECT event_id AS res_event_id, product, session_id, seq AS res_seq, ts_utc AS res_ts,
                   text AS res_text, content_json AS res_json, source_flags AS res_flags,
                   json_extract_string(source_flags, '$.tool_use_id') AS tool_use_id
            FROM events
            WHERE product IN ('claudeCode', 'cowork')
              AND kind = 'tool_result'
              AND json_extract_string(source_flags, '$.tool_use_id') IS NOT NULL
        )
        SELECT r.res_event_id, c.call_event_id, c.product, c.session_id, r.res_seq, r.res_ts,
               c.cwd, c.call_json, c.call_text, r.res_text, r.res_flags, r.res_json
        FROM calls c
        JOIN results r
          ON c.product = r.product AND c.session_id = r.session_id AND c.tool_use_id = r.tool_use_id
        """
    ).fetchall()
    for (
        res_eid,
        call_eid,
        prod,
        sid,
        res_seq,
        res_ts,
        cwd,
        call_json,
        call_text,
        res_text,
        res_flags,
        res_json,
    ) in claude_pairs:
        cmd_str = ""
        if call_json:
            try:
                co = json.loads(call_json)
                if isinstance(co, dict):
                    inp = co.get("input") if isinstance(co.get("input"), dict) else co
                    cmd_str = _command_to_str(inp.get("command") or "")
            except (TypeError, ValueError):
                pass
        if not cmd_str and call_text:
            cmd_str = call_text
        ckind = classify_check_command(cmd_str)
        if not ckind:
            continue
        is_err = False
        if res_flags:
            try:
                rf = json.loads(res_flags)
                if isinstance(rf, dict) and rf.get("is_error") is True:
                    is_err = True
            except (TypeError, ValueError):
                pass
        if not is_err and res_json:
            try:
                rj = json.loads(res_json)
                if isinstance(rj, dict) and rj.get("is_error") is True:
                    is_err = True
            except (TypeError, ValueError):
                pass
        exit_code = None
        m_ec = _NONZERO_EXIT_RE.search(res_text or "")
        if m_ec:
            exit_code = int(m_ec.group(1))
            is_err = True
        passed = not is_err
        check_id = hashlib.sha1(f"{prod}\x1f{res_eid}".encode()).hexdigest()[:24]
        checks.append(
            {
                "check_id": check_id,
                "event_id": res_eid,
                "call_event_id": call_eid,
                "product": prod,
                "session_id": sid,
                "seq": int(res_seq),
                "ts_utc": res_ts,
                "check_kind": ckind,
                "command": cmd_str[:2000],
                "passed": passed,
                "exit_code": exit_code,
                "is_error": is_err,
                "cwd": cwd,
                "output_excerpt": (res_text or "")[:1500],
                "fail_then_pass": False,
            }
        )

    # Mark fail_then_pass recovery transitions within each (product, session_id).
    checks.sort(key=lambda r: (r["product"], r["session_id"], r["seq"], r["check_id"]))
    last_failed: dict[tuple[str, str], bool] = {}
    for rec in checks:
        skey = (rec["product"], rec["session_id"])
        if rec["passed"]:
            if last_failed.get(skey):
                rec["fail_then_pass"] = True
            last_failed[skey] = False
        else:
            last_failed[skey] = True

    schema = pa.schema(
        [
            ("check_id", pa.string()),
            ("event_id", pa.string()),
            ("call_event_id", pa.string()),
            ("product", pa.string()),
            ("session_id", pa.string()),
            ("seq", pa.int32()),
            ("ts_utc", pa.timestamp("us", tz="UTC")),
            ("check_kind", pa.string()),
            ("command", pa.large_string()),
            ("passed", pa.bool_()),
            ("exit_code", pa.int32()),
            ("is_error", pa.bool_()),
            ("cwd", pa.string()),
            ("output_excerpt", pa.large_string()),
            ("fail_then_pass", pa.bool_()),
        ]
    )
    cols = {f.name: [r.get(f.name) for r in checks] for f in schema}
    arrow_tbl = pa.table(cols, schema=schema)
    con.register("_parsed_checks_arrow", arrow_tbl)
    con.execute("DROP TABLE IF EXISTS parsed_checks")
    con.execute("CREATE TABLE parsed_checks AS SELECT * FROM _parsed_checks_arrow")
    con.unregister("_parsed_checks_arrow")
    return len(checks)


def build_claude_file_history(
    con: duckdb.DuckDBPyConnection,
    *,
    lake_raw: str | None = None,
    home: str | None = None,
    roots: list[str] | None = None,
) -> int:
    """Ingest `~/.claude/file-history` and lake `macLive/claudeFileHistory` snapshots."""
    raw_dir = lake_raw if lake_raw is not None else DEFAULT_LAKE_RAW
    home_dir = home if home is not None else HOME
    if roots is None:
        roots = []
        if os.path.isdir(raw_dir):
            roots.extend(sorted(glob.glob(os.path.join(raw_dir, "*", "macLive", "claudeFileHistory"))))
        live_fh = os.path.join(home_dir, ".claude", "file-history")
        if os.path.isdir(live_fh):
            roots.append(live_fh)

    records: dict[tuple[str, str], dict[str, Any]] = {}
    for root_dir in roots:
        if not os.path.isdir(root_dir):
            continue
        for sess_name in sorted(os.listdir(root_dir)):
            if sess_name.startswith("."):
                continue
            sess_dir = os.path.join(root_dir, sess_name)
            if not os.path.isdir(sess_dir):
                continue
            for fname in sorted(os.listdir(sess_dir)):
                if fname.startswith("."):
                    continue
                fpath = os.path.join(sess_dir, fname)
                if not os.path.isfile(fpath):
                    continue
                try:
                    with open(fpath, "rb") as fh:
                        raw = fh.read()
                    st = os.stat(fpath)
                except OSError:
                    continue
                fhash, _, ver_str = fname.partition("@v")
                ver = int(ver_str) if ver_str.isdigit() else None
                preview = raw[:2000].decode("utf-8", "replace")
                rec = {
                    "session_id": sess_name,
                    "file_name": fname,
                    "file_hash": fhash,
                    "version": ver,
                    "size_bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "mtime_utc": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
                    "source_path": fpath,
                    "text_preview": preview,
                }
                records[(sess_name, fname)] = rec

    schema = pa.schema(
        [
            ("session_id", pa.string()),
            ("file_name", pa.string()),
            ("file_hash", pa.string()),
            ("version", pa.int32()),
            ("size_bytes", pa.int64()),
            ("sha256", pa.string()),
            ("mtime_utc", pa.timestamp("us", tz="UTC")),
            ("source_path", pa.string()),
            ("text_preview", pa.large_string()),
        ]
    )
    rows = list(records.values())
    cols = {f.name: [r.get(f.name) for r in rows] for f in schema}
    arrow_tbl = pa.table(cols, schema=schema)
    con.register("_claude_file_history_arrow", arrow_tbl)
    con.execute("DROP TABLE IF EXISTS claude_file_history")
    con.execute("CREATE TABLE claude_file_history AS SELECT * FROM _claude_file_history_arrow")
    con.unregister("_claude_file_history_arrow")
    return len(rows)


def build_codex_runtime_logs(
    con: duckdb.DuckDBPyConnection,
    *,
    lake_raw: str | None = None,
    home: str | None = None,
    db_paths: list[str] | None = None,
) -> int:
    """Ingest lake `macLive/codexLogs.sqlite` and live `~/.codex/logs_2.sqlite`."""
    raw_dir = lake_raw if lake_raw is not None else DEFAULT_LAKE_RAW
    home_dir = home if home is not None else HOME
    if db_paths is None:
        db_paths = []
        if os.path.isdir(raw_dir):
            db_paths.extend(sorted(glob.glob(os.path.join(raw_dir, "*", "macLive", "codexLogs.sqlite"))))
        live_log = os.path.join(home_dir, ".codex", "logs_2.sqlite")
        if os.path.isfile(live_log):
            db_paths.append(live_log)

    by_id: dict[int, dict[str, Any]] = {}
    for dbp in db_paths:
        if not os.path.isfile(dbp):
            continue
        tmp_dir = None
        try:
            sq, tmp_dir = _open_sqlite_ro(dbp)
            for row in sq.execute(
                """
                SELECT id, ts, ts_nanos, level, target, feedback_log_body, file, line, thread_id
                FROM logs
                """
            ):
                lid, ts_s, ts_ns, level, target, body, src_file, src_line, tid = row
                ts_val = None
                if ts_s is not None:
                    try:
                        ts_val = datetime.fromtimestamp(
                            float(ts_s) + (float(ts_ns or 0) / 1e9), tz=timezone.utc
                        )
                    except (TypeError, ValueError, OSError, OverflowError):
                        ts_val = None
                by_id[int(lid)] = {
                    "log_id": int(lid),
                    "ts_utc": ts_val,
                    "level": level,
                    "target": target,
                    "thread_id": tid,
                    "file": src_file,
                    "line": int(src_line) if src_line is not None else None,
                    "message": body,
                    "source_path": dbp,
                }
            sq.close()
        except Exception as exc:
            print(f"[extractExecutionSignals] WARN codexLogs {dbp}: {exc}")
        finally:
            if tmp_dir and os.path.isdir(tmp_dir):
                shutil.rmtree(tmp_dir, ignore_errors=True)

    schema = pa.schema(
        [
            ("log_id", pa.int64()),
            ("ts_utc", pa.timestamp("us", tz="UTC")),
            ("level", pa.string()),
            ("target", pa.string()),
            ("thread_id", pa.string()),
            ("file", pa.string()),
            ("line", pa.int32()),
            ("message", pa.large_string()),
            ("source_path", pa.string()),
        ]
    )
    rows = [by_id[k] for k in sorted(by_id)]
    cols = {f.name: [r.get(f.name) for r in rows] for f in schema}
    arrow_tbl = pa.table(cols, schema=schema)
    con.register("_codex_runtime_logs_arrow", arrow_tbl)
    con.execute("DROP TABLE IF EXISTS codex_runtime_logs")
    con.execute("CREATE TABLE codex_runtime_logs AS SELECT * FROM _codex_runtime_logs_arrow")
    con.unregister("_codex_runtime_logs_arrow")
    return len(rows)


def build_all_signal_tables(
    con: duckdb.DuckDBPyConnection,
    *,
    lake_raw: str | None = None,
    home: str | None = None,
    out_dir: str | None = None,
) -> dict[str, int]:
    """Build all five Checkpoint 1 derived signal tables in `con`."""
    counts = {
        "codex_thread_turns": build_codex_thread_turns(con, lake_raw=lake_raw, home=home),
        "code_edits": build_code_edits(con),
        "parsed_checks": build_parsed_checks(con),
        "claude_file_history": build_claude_file_history(con, lake_raw=lake_raw, home=home),
        "codex_runtime_logs": build_codex_runtime_logs(con, lake_raw=lake_raw, home=home),
    }
    if out_dir:
        for tbl in ("codex_thread_turns", "code_edits", "parsed_checks"):
            con.execute(f"copy {tbl} to '{out_dir}/{tbl}.parquet' (format parquet, compression zstd)")
    return counts


if __name__ == "__main__":
    db_path = os.path.join(DEFAULT_ROOT, "warehouse", "corpus.duckdb")
    con = duckdb.connect(db_path)
    try:
        res = build_all_signal_tables(con, out_dir=os.path.join(DEFAULT_ROOT, "warehouse"))
        print("extractExecutionSignals:", json.dumps(res, indent=2))
    finally:
        con.close()
