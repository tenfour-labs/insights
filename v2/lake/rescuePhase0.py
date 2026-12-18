"""Phase 0 read-only rescue archival into ~/data/aiCorpus/lake/raw/20261211_phase0Rescue/.

Captures:
  1. Recoverable /Volumes/X10_CAMERA/macOffload20261130 archives (strictly read-only on X10):
     - archive/backups/agentStack20260606200002.tar
     - archive/checkpoints/capture-warehouse-combined-20260827T202127Z.tar
  2. Antigravity CLI + IDE transcripts and swarm boards.
  3. All .teamup/ runs and SQLite online-backed-up board.sqlite databases across ~/projects/active and ~/.
  4. Fresh Dec 7-11 live Claude Code, Codex, Hermes, Gemini CLI, and OpenCode stores.
  5. Writes manifest.json with exact file counts, byte totals, and SHA-256 hashes, then locks all
     rescued files read-only (chmod 0444) and directories a-w.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import captureRaw  # noqa: E402

HOME = Path.home()
LAKE_RAW = Path(os.environ.get("AICORPUS_LAKE", HOME / "data" / "aiCorpus" / "lake")) / "raw"
DEFAULT_NAME = "20261211_phase0Rescue"
CUTOFF_UTC = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc).timestamp()

X10_SOURCES = [
    (
        "x10Offload20261130/archive/backups/agentStack20260606200002.tar",
        Path("/Volumes/X10_CAMERA/macOffload20261130/archive/backups/agentStack20260606200002.tar"),
    ),
    (
        "x10Offload20261130/archive/checkpoints/capture-warehouse-combined-20260827T202127Z.tar",
        Path("/Volumes/X10_CAMERA/macOffload20261130/archive/checkpoints/capture-warehouse-combined-20260827T202127Z.tar"),
    ),
]


def _sha256_copy_stream(src: Path, dst: Path) -> tuple[int, str]:
    """Read-only streaming copy (used for external volume X10) returning (bytes, sha256)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    total = 0
    with src.open("rb") as rf, dst.open("wb") as wf:
        while True:
            buf = rf.read(8 * 1024 * 1024)
            if not buf:
                break
            wf.write(buf)
            h.update(buf)
            total += len(buf)
    st = src.stat()
    os.utime(dst, (st.st_atime, st.st_mtime))
    return total, h.hexdigest()


def _clone_or_copy(src: Path, dst: Path) -> str:
    dst.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(["cp", "-Rcp", str(src), str(dst)], capture_output=True)
    if res.returncode == 0:
        return "apfs_clone"
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst)
    return "copy2"


def _hash_entry(task: tuple[str, str, str, str, str]) -> dict[str, Any]:
    abs_path, rel_path, category, origin_path, copy_method = task
    p = Path(abs_path)
    st = p.lstat()
    if p.is_symlink():
        return {
            "relPath": rel_path,
            "category": category,
            "originPath": origin_path,
            "copyMethod": copy_method,
            "symlinkTo": os.readlink(abs_path),
            "bytes": 0,
            "sha256": None,
            "mtimeUtc": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
        }
    return {
        "relPath": rel_path,
        "category": category,
        "originPath": origin_path,
        "copyMethod": copy_method,
        "bytes": st.st_size,
        "sha256": captureRaw.sha_of(abs_path),
        "mtimeUtc": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
    }


def _verify_sqlite_ro(path: Path) -> dict[str, Any]:
    con = sqlite3.connect(f"file:{quote(str(path))}?mode=ro&immutable=1", uri=True)
    try:
        chk = con.execute("PRAGMA quick_check").fetchone()
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        return {"ok": bool(chk and chk[0] == "ok"), "tableCount": len(tables)}
    finally:
        con.close()


def run_rescue(snapshot_name: str = DEFAULT_NAME) -> dict[str, Any]:
    t0 = time.time()
    final_dir = LAKE_RAW / snapshot_name
    part_dir = LAKE_RAW / f"{snapshot_name}.partial"
    if final_dir.exists() or part_dir.exists():
        raise SystemExit(f"Target already exists: {final_dir} or {part_dir}")
    part_dir.mkdir(parents=True, exist_ok=True)

    prehashed: list[dict[str, Any]] = []
    to_hash: list[tuple[str, str, str, str, str]] = []
    sqlite_verified: list[dict[str, Any]] = []
    x10_checks: list[dict[str, Any]] = []

    def queue_tree(dst_root: Path, origin_root: Path, category: str, method: str) -> None:
        if dst_root.is_dir() and not dst_root.is_symlink():
            for dp, _, fs in os.walk(dst_root):
                for fn in sorted(fs):
                    if fn == ".DS_Store":
                        continue
                    fp = Path(dp) / fn
                    rel_in = fp.relative_to(dst_root)
                    to_hash.append(
                        (
                            str(fp),
                            str(fp.relative_to(part_dir)),
                            category,
                            str(origin_root / rel_in),
                            method,
                        )
                    )
        else:
            to_hash.append(
                (
                    str(dst_root),
                    str(dst_root.relative_to(part_dir)),
                    category,
                    str(origin_root),
                    method,
                )
            )

    # 1. X10 archives (strictly read-only on /Volumes/X10_CAMERA)
    print("[1/4] Copying X10 archives (read-only stream + inline SHA-256)...", flush=True)
    for rel_dst, src in X10_SOURCES:
        if not src.is_file():
            raise FileNotFoundError(f"Expected X10 archive missing: {src}")
        st_before = src.stat()
        dst = part_dir / rel_dst
        t1 = time.time()
        nbytes, digest = _sha256_copy_stream(src, dst)
        st_after = src.stat()
        assert st_before.st_size == st_after.st_size == nbytes, f"X10 size changed during read: {src}"
        assert st_before.st_mtime == st_after.st_mtime, f"X10 mtime changed during read: {src}"
        x10_checks.append(
            {
                "originPath": str(src),
                "bytes": nbytes,
                "sha256": digest,
                "sourceUntouched": True,
                "copySeconds": round(time.time() - t1, 2),
            }
        )
        prehashed.append(
            {
                "relPath": rel_dst,
                "category": "x10Offload20261130",
                "originPath": str(src),
                "copyMethod": "stream_ro_sha256",
                "bytes": nbytes,
                "sha256": digest,
                "mtimeUtc": datetime.fromtimestamp(st_before.st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
            }
        )
        print(f"  x10: {src.name} ({nbytes/1e9:.2f} GB, sha256={digest[:12]}..., {time.time()-t1:.1f}s)", flush=True)

    # 2. Antigravity CLI + IDE transcripts and swarm boards
    print("[2/4] Capturing Antigravity CLI + IDE transcripts and swarm boards...", flush=True)
    ag_specs = [
        ("antigravityCli", HOME / ".gemini/antigravity-cli/brain"),
        ("antigravityIde", HOME / ".gemini/antigravity/brain"),
    ]
    for cat, brain_root in ag_specs:
        if not brain_root.is_dir():
            continue
        patterns = [
            str(brain_root / "*" / ".system_generated" / "logs" / "transcript*.jsonl"),
            str(brain_root / "*" / ".system_generated" / "swarm" / "*"),
        ]
        matched = sorted({m for pat in patterns for m in glob.glob(pat)})
        for m in matched:
            src = Path(m)
            if not src.is_file():
                continue
            rel_sub = src.relative_to(brain_root)
            dst = part_dir / cat / rel_sub
            method = _clone_or_copy(src, dst)
            queue_tree(dst, src, cat, method)
        print(f"  {cat}: {len(matched)} files", flush=True)

    # 3. All .teamup/ runs + online-backed-up board.sqlite DBs
    print("[3/4] Capturing all .teamup/ runs and SQLite online-backed-up board.sqlite DBs...", flush=True)
    run_dirs = captureRaw.find_teamup_targets(["projects/active", "."], "runs")
    for rd in run_dirs:
        src = Path(rd)
        flat = os.path.relpath(rd, HOME).replace(os.sep, "__")
        dst = part_dir / "teamup" / "runs" / flat
        method = _clone_or_copy(src, dst)
        queue_tree(dst, src, "teamupRuns", method)
    board_dbs = captureRaw.find_teamup_targets(["projects/active", "."], "board.sqlite")
    for bdb in board_dbs:
        src = Path(bdb)
        flat = os.path.relpath(bdb, HOME).replace(os.sep, "__")
        dst = part_dir / "teamup" / "boards" / flat
        dst.parent.mkdir(parents=True, exist_ok=True)
        method = captureRaw.copy_sqlite(str(src), str(dst))
        ver = _verify_sqlite_ro(dst)
        if not ver["ok"]:
            raise RuntimeError(f"SQLite verification failed on {dst}")
        sqlite_verified.append({"relPath": str(dst.relative_to(part_dir)), "originPath": str(src), **ver})
        queue_tree(dst, src, "teamupBoards", method)
    print(f"  teamup: {len(run_dirs)} run roots, {len(board_dbs)} online-backed-up board.sqlite DBs (100% quick_check ok)", flush=True)

    # 4. Fresh Dec 7-11 live Claude Code, Codex, Hermes, Gemini CLI, and OpenCode stores
    print("[4/4] Capturing fresh Dec 7-11 live Claude Code, Codex, Hermes, Gemini, and OpenCode sessions...", flush=True)
    live_root = part_dir / "liveRecent20261207_20261211"

    def copy_recent_tree(src_base: Path, dst_sub: str, category: str, exts: tuple[str, ...] | None = None, all_files: bool = False) -> int:
        if not src_base.is_dir():
            return 0
        count = 0
        for dp, _, fs in os.walk(src_base):
            for fn in sorted(fs):
                if fn == ".DS_Store":
                    continue
                if exts and not fn.endswith(exts):
                    continue
                fp = Path(dp) / fn
                try:
                    st = fp.lstat()
                except OSError:
                    continue
                if not all_files and st.st_mtime < CUTOFF_UTC:
                    continue
                rel = fp.relative_to(src_base)
                dst = live_root / dst_sub / rel
                method = _clone_or_copy(fp, dst)
                queue_tree(dst, fp, category, method)
                count += 1
        return count

    n_cc = copy_recent_tree(HOME / ".claude/projects", "claudeProjects", "liveClaudeRecent", (".jsonl", ".json"))
    n_cx = copy_recent_tree(HOME / ".codex/sessions", "codexSessions", "liveCodexRecent", (".jsonl", ".jsonl.zst"))
    n_hm = copy_recent_tree(HOME / ".hermes/sessions", "hermesSessions", "liveHermesRecent", all_files=True)
    n_gm = copy_recent_tree(HOME / ".gemini/tmp", "geminiTmpChats", "liveGeminiRecent", (".jsonl", ".json"), all_files=True)

    # Include history files and online-backed-up SQLite state DBs
    for rel_src, dst_rel, cat, is_sql in [
        (".claude/history.jsonl", "claudeHistory.jsonl", "liveClaudeRecent", False),
        (".codex/history.jsonl", "codexHistory.jsonl", "liveCodexRecent", False),
        (".codex/state_5.sqlite", "codexState5.sqlite", "liveCodexRecent", True),
        (".hermes/state.db", "hermesState.sqlite", "liveHermesRecent", True),
        (".local/share/opencode/opencode.db", "opencode.sqlite", "liveOpencode", True),
    ]:
        src = HOME / rel_src
        if not src.is_file():
            continue
        dst = live_root / dst_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if is_sql:
            method = captureRaw.copy_sqlite(str(src), str(dst))
            ver = _verify_sqlite_ro(dst)
            if not ver["ok"]:
                raise RuntimeError(f"SQLite verification failed on {dst}")
            sqlite_verified.append({"relPath": str(dst.relative_to(part_dir)), "originPath": str(src), **ver})
        else:
            method = _clone_or_copy(src, dst)
        queue_tree(dst, src, cat, method)
    print(f"  live recent: claude={n_cc}, codex={n_cx}, hermes={n_hm}, gemini={n_gm} (+ histories & SQLite backups)", flush=True)

    # Hash all remaining copied files in parallel
    print(f"Hashing {len(to_hash)} copied files...", flush=True)
    with ProcessPoolExecutor(max_workers=8) as ex:
        hashed_entries = list(ex.map(_hash_entry, to_hash, chunksize=32))

    all_entries = sorted(prehashed + hashed_entries, key=lambda r: r["relPath"])
    by_cat: dict[str, dict[str, int]] = {}
    total_bytes = 0
    for rec in all_entries:
        c = rec["category"]
        if c not in by_cat:
            by_cat[c] = {"files": 0, "bytes": 0}
        by_cat[c]["files"] += 1
        by_cat[c]["bytes"] += int(rec["bytes"] or 0)
        total_bytes += int(rec["bytes"] or 0)

    manifest_obj = {
        "snapshot": snapshot_name,
        "createdAtUtc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cutoffUtcForLiveRecent": "2026-12-07T00:00:00+00:00",
        "durationSeconds": round(time.time() - t0, 2),
        "summary": {
            "totalFiles": len(all_entries),
            "totalBytes": total_bytes,
            "byCategory": by_cat,
            "sqliteBackupsVerified": len(sqlite_verified),
            "teamupRunRoots": len(run_dirs),
            "teamupBoardsBackedUp": len(board_dbs),
        },
        "x10ReadOnlyChecks": x10_checks,
        "sqliteBackups": sqlite_verified,
        "files": all_entries,
    }
    manifest_path = part_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest_obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Lock every copied file to 0444 (read-only) and every directory a-w
    for dp, _, fs in os.walk(part_dir):
        for fn in fs:
            fp = os.path.join(dp, fn)
            if not os.path.islink(fp):
                os.chmod(fp, 0o444)
    for dp, _, _ in os.walk(part_dir, topdown=False):
        os.chmod(dp, 0o555)

    os.rename(part_dir, final_dir)
    print(
        f"COMPLETE: {final_dir} | {len(all_entries)} files | {total_bytes/1e9:.2f} GB | "
        f"{len(sqlite_verified)} SQLite backups verified | {time.time()-t0:.1f}s",
        flush=True,
    )
    return manifest_obj["summary"]


if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_NAME
    summary = run_rescue(name)
    print(json.dumps(summary, indent=2))
