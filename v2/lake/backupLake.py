"""Encrypted, deduplicated off-disk backup of ~/data/aiCorpus/lake to fg-backstage via restic over SFTP.

Usage:
  uv run python lake/backupLake.py init
  uv run python lake/backupLake.py backup --scope all
  uv run python lake/backupLake.py backup --scope latest
  uv run python lake/backupLake.py verify-restore
  uv run python lake/backupLake.py prune-tombstones
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tombstones

HOME = Path.home()
LAKE_DIR = Path(os.environ.get("AICORPUS_LAKE", HOME / "data" / "aiCorpus" / "lake"))
LIVE_DIR = Path(os.environ.get("AICORPUS_LIVE", HOME / "data" / "aiCorpus" / "live"))
WAREHOUSE_DIR = Path(os.environ.get("AICORPUS_WAREHOUSE", HOME / "data" / "aiCorpus" / "warehouse"))
MANIFEST_DIR = LAKE_DIR / "manifest"
DEFAULT_REMOTE_HOST = os.environ.get("AICORPUS_BACKUP_HOST", "fg-backstage")
# SSH and restic SFTP both resolve relative paths from the remote user's home.
DEFAULT_REMOTE_PATH = os.environ.get("AICORPUS_BACKUP_PATH", "Backups/aiCorpusLake")
DEFAULT_KEY_FILE = Path(
    os.environ.get(
        "AICORPUS_BACKUP_KEY_FILE",
        HOME / ".config" / "secrets" / "aiCorpusLakeBackupKey",
    )
)


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _repo_url(host: str, remote_path: str) -> str:
    return f"sftp:{host}:{remote_path}"


def _restic_bin() -> str:
    found = shutil.which("restic")
    if not found:
        raise RuntimeError("restic binary not found on PATH (install via `brew install restic`)")
    return found


def ensure_key_file(key_file: Path = DEFAULT_KEY_FILE) -> Path:
    key_file.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(key_file.parent, 0o700)
    if not key_file.exists():
        old_umask = os.umask(0o077)
        try:
            secret = secrets.token_urlsafe(48)
            key_file.write_text(secret + "\n", encoding="utf-8")
            os.chmod(key_file, 0o600)
        finally:
            os.umask(old_umask)
    else:
        os.chmod(key_file, 0o600)
    return key_file


def _run_restic(
    args: list[str],
    repo: str,
    key_file: Path,
    capture: bool = True,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    cmd = [_restic_bin(), "-r", repo, "--password-file", str(key_file), *args]
    return subprocess.run(
        cmd,
        capture_output=capture,
        text=True,
        check=check,
    )


def _snapshot_sqlite_online(src: Path, dst: Path) -> Path | None:
    """Safely snapshot an active SQLite database (including WAL mode) via SQLite online backup + quick_check."""
    if not src.exists():
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.tmp"
    if tmp.exists():
        tmp.unlink()

    def _run_backup(con: sqlite3.Connection) -> None:
        dst_con = sqlite3.connect(str(tmp))
        try:
            con.backup(dst_con)
            dst_con.execute("PRAGMA journal_mode=DELETE")
            chk = dst_con.execute("PRAGMA quick_check").fetchone()
            if not chk or chk[0] != "ok":
                raise RuntimeError(f"SQLite quick_check failed for {dst}: {chk}")
        finally:
            dst_con.close()

    try:
        from urllib.parse import quote

        src_con = sqlite3.connect(f"file:{quote(str(src))}?mode=ro", uri=True, timeout=2.0)
        try:
            src_con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            _run_backup(src_con)
        finally:
            src_con.close()
    except sqlite3.OperationalError:
        # Staged fallback when another process holds an exclusive lock: copy db + wal/shm/journal, then backup
        with tempfile.TemporaryDirectory(prefix="tf_sqlite_stage_") as tmpdir:
            staged = Path(tmpdir) / src.name
            for suffix in ("", "-wal", "-shm", "-journal"):
                s = Path(str(src) + suffix)
                if s.exists():
                    d = Path(str(staged) + suffix)
                    cp = subprocess.run(["cp", "-c", str(s), str(d)], capture_output=True)
                    if cp.returncode != 0:
                        shutil.copy2(s, d)
            if tmp.exists():
                tmp.unlink()
            staged_con = sqlite3.connect(str(staged), timeout=5.0)
            try:
                _run_backup(staged_con)
            finally:
                staged_con.close()

    os.replace(tmp, dst)
    return dst


def _snapshot_live_telemetry() -> Path | None:
    return _snapshot_sqlite_online(LIVE_DIR / "telemetry.sqlite", LIVE_DIR / "telemetry.backup.sqlite")


def _snapshot_judgment_stores() -> list[dict[str, Any]]:
    """Snapshot human judgment SQLite databases (`studioState.sqlite`, `inspectorNotes.sqlite`) safely."""
    out: list[dict[str, Any]] = []
    for name in ("studioState.sqlite", "inspectorNotes.sqlite"):
        src = WAREHOUSE_DIR / name
        dst = LIVE_DIR / name.replace(".sqlite", ".backup.sqlite")
        snapped = _snapshot_sqlite_online(src, dst)
        if snapped is not None and snapped.is_file():
            out.append(
                {
                    "name": name,
                    "sourcePath": str(src),
                    "backupPath": str(snapped),
                    "bytes": snapped.stat().st_size,
                    "sha256": _sha256_file(snapped),
                }
            )
    return out


def cmd_init(host: str, remote_path: str, key_file: Path) -> dict[str, Any]:
    ensure_key_file(key_file)
    subprocess.run(
        [
            "ssh",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "BatchMode=yes",
            host,
            f"mkdir -p '{remote_path}' && chmod 700 '{remote_path}'",
        ],
        check=True,
    )
    repo = _repo_url(host, remote_path)
    probe = _run_restic(["cat", "config"], repo, key_file, check=False)
    if probe.returncode == 0:
        return {"status": "already_initialized", "repo": repo, "keyFile": str(key_file)}
    res = _run_restic(["init"], repo, key_file, check=True)
    return {
        "status": "initialized",
        "repo": repo,
        "keyFile": str(key_file),
        "output": res.stdout.strip(),
    }


def _latest_snapshot_dir() -> Path:
    raw = LAKE_DIR / "raw"
    snaps = sorted(
        p for p in raw.iterdir() if p.is_dir() and not p.name.endswith(".partial")
    )
    if not snaps:
        raise RuntimeError(f"No raw snapshots found in {raw}")
    return snaps[-1]


def cmd_backup(
    host: str,
    remote_path: str,
    key_file: Path,
    scope: str = "all",
    tag: str | None = None,
) -> dict[str, Any]:
    repo = _repo_url(host, remote_path)
    ensure_key_file(key_file)
    reg = tombstones.sync_tombstones(MANIFEST_DIR)
    excludes_file = MANIFEST_DIR / "backupExcludes.txt"

    backup_paths: list[str] = []
    if scope == "all":
        backup_paths.append(str(LAKE_DIR))
    elif scope == "latest":
        latest = _latest_snapshot_dir()
        backup_paths.extend([str(MANIFEST_DIR), str(latest)])
    elif scope == "manifest":
        backup_paths.append(str(MANIFEST_DIR))
    else:
        raise ValueError(f"Unknown scope: {scope}")

    live_snap = _snapshot_live_telemetry()
    if live_snap is not None:
        backup_paths.append(str(live_snap))

    judgment_snaps = _snapshot_judgment_stores()
    for jsnap in judgment_snaps:
        backup_paths.append(str(jsnap["backupPath"]))

    args = [
        "backup",
        "--json",
        "--compression",
        "auto",
        "--exclude-file",
        str(excludes_file),
        "--tag",
        tag or f"corpus-lake-{scope}",
        *backup_paths,
    ]
    proc = _run_restic(args, repo, key_file, check=True)
    summary: dict[str, Any] = {}
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if obj.get("message_type") == "summary":
                summary = obj
        except json.JSONDecodeError:
            continue

    receipt = {
        "tsUtc": _now_utc(),
        "repo": repo,
        "scope": scope,
        "paths": backup_paths,
        "snapshotId": summary.get("snapshot_id"),
        "filesNew": summary.get("files_new"),
        "filesChanged": summary.get("files_changed"),
        "filesUnmodified": summary.get("files_unmodified"),
        "dataAddedBytes": summary.get("data_added"),
        "totalBytesProcessed": summary.get("total_bytes_processed"),
        "totalDurationSec": summary.get("total_duration"),
        "judgmentStoresBackedUp": judgment_snaps,
        "tombstones": {
            "forgottenTurnKeys": len(reg["forgottenTurnKeys"]),
            "excludedPathPatterns": len(reg["excludedPathPatterns"]),
            "excludedSessionIds": len(reg["excludedSessionIds"]),
        },
    }
    history_path = MANIFEST_DIR / "backupHistory.jsonl"
    with history_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(receipt) + "\n")
    return receipt


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def cmd_verify_restore(
    host: str,
    remote_path: str,
    key_file: Path,
    snapshot_id: str = "latest",
    sample_count: int = 5,
) -> dict[str, Any]:
    repo = _repo_url(host, remote_path)
    snaps_proc = _run_restic(["snapshots", "--json"], repo, key_file, check=True)
    snaps = json.loads(snaps_proc.stdout or "[]")
    if not snaps:
        raise RuntimeError(f"No restic snapshots found in {repo}")

    if snapshot_id == "latest":
        chosen = snaps[-1]
    else:
        matches = [s for s in snaps if str(s.get("id", "")).startswith(snapshot_id)]
        if not matches:
            raise RuntimeError(f"Snapshot {snapshot_id} not found in {repo}")
        chosen = matches[-1]
    snap_short = chosen.get("short_id") or str(chosen.get("id", ""))[:8]

    # 1. Verify repository metadata + 1% pack data integrity
    check_proc = _run_restic(["check", "--read-data-subset=1%"], repo, key_file, check=True)

    # 2. Pick real files from the latest snapshot manifest to restore and checksum-verify
    latest_snap_dir = _latest_snapshot_dir()
    snap_name = latest_snap_dir.name
    files_manifest = MANIFEST_DIR / f"files{snap_name}.jsonl"
    expected_entries: list[tuple[Path, str]] = []

    if files_manifest.exists():
        wanted_fragments = [
            "knowledgeC.db",
            "zshHistory",
            "browserHistory",
            "codex",
            "claude",
        ]
        by_bucket: dict[str, tuple[Path, str]] = {}
        fallback: list[tuple[Path, str]] = []
        for raw in files_manifest.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            rec = json.loads(raw)
            lake_rel = rec.get("lakePath") or rec.get("rel")
            sha = rec.get("sha256")
            size = int(rec.get("bytes") or 0)
            if not lake_rel or not sha or size <= 0 or size > 45 * 1024 * 1024:
                continue
            abs_p = (
                LAKE_DIR / lake_rel
                if rec.get("lakePath")
                else latest_snap_dir / lake_rel
            )
            if not abs_p.exists():
                continue
            matched = False
            for frag in wanted_fragments:
                if frag not in by_bucket and frag.lower() in lake_rel.lower():
                    by_bucket[frag] = (abs_p, sha)
                    matched = True
                    break
            if not matched and len(fallback) < sample_count:
                fallback.append((abs_p, sha))
            if len(by_bucket) >= sample_count:
                break
        expected_entries.extend(list(by_bucket.values())[:sample_count])
        for item in fallback:
            if len(expected_entries) >= sample_count:
                break
            expected_entries.append(item)

    # Always include SHA256SUMS and coverage JSON
    for extra in (MANIFEST_DIR / "SHA256SUMS", MANIFEST_DIR / f"coverage{snap_name}.json"):
        if extra.exists():
            expected_entries.append((extra, _sha256_file(extra)))

    verified: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="corpus-restore-verify-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        include_args: list[str] = []
        for abs_p, _ in expected_entries:
            include_args.extend(["--include", str(abs_p)])
        _run_restic(
            ["restore", chosen["id"], "--target", str(tmp_path), *include_args],
            repo,
            key_file,
            check=True,
        )
        for abs_p, expected_sha in expected_entries:
            restored = tmp_path / str(abs_p).lstrip("/")
            if not restored.exists():
                raise RuntimeError(f"Restored file missing from archive: {abs_p}")
            actual_sha = _sha256_file(restored)
            if actual_sha != expected_sha:
                raise RuntimeError(
                    f"SHA-256 mismatch on restored {abs_p}: expected {expected_sha}, got {actual_sha}"
                )
            verified.append(
                {
                    "path": str(abs_p),
                    "bytes": restored.stat().st_size,
                    "sha256": actual_sha,
                    "match": True,
                }
            )

    report = {
        "verifiedAtUtc": _now_utc(),
        "repo": repo,
        "snapshotId": chosen["id"],
        "snapshotShortId": snap_short,
        "snapshotTime": chosen.get("time"),
        "resticCheckOk": check_proc.returncode == 0,
        "verifiedFileCount": len(verified),
        "verifiedFiles": verified,
    }
    report_path = MANIFEST_DIR / "lastRestoreCheck.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def cmd_prune_tombstones(host: str, remote_path: str, key_file: Path) -> dict[str, Any]:
    repo = _repo_url(host, remote_path)
    reg = tombstones.sync_tombstones(MANIFEST_DIR)
    patterns = reg.get("excludedPathPatterns") or []
    if not patterns:
        return {"status": "noop", "reason": "No tombstoned path patterns to purge", "repo": repo}
    excludes_file = MANIFEST_DIR / "backupExcludes.txt"
    rw = _run_restic(
        ["rewrite", "--forget", "--exclude-file", str(excludes_file)],
        repo,
        key_file,
        check=True,
    )
    pr = _run_restic(["prune"], repo, key_file, check=True)
    return {
        "status": "pruned",
        "repo": repo,
        "excludedPathPatterns": patterns,
        "rewriteOutput": rw.stdout.strip(),
        "pruneOutput": pr.stdout.strip(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Encrypted off-disk backup of aiCorpus lake to fg-backstage")
    parser.add_argument("command", choices=["init", "backup", "verify-restore", "prune-tombstones"])
    parser.add_argument("--host", default=DEFAULT_REMOTE_HOST)
    parser.add_argument("--remote-path", default=DEFAULT_REMOTE_PATH)
    parser.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    parser.add_argument("--scope", choices=["all", "latest", "manifest"], default="all")
    parser.add_argument("--snapshot", default="latest")
    parser.add_argument("--sample-count", type=int, default=5)
    parser.add_argument("--tag", default=None)
    args = parser.parse_args()

    if args.command == "init":
        out = cmd_init(args.host, args.remote_path, args.key_file)
    elif args.command == "backup":
        out = cmd_backup(args.host, args.remote_path, args.key_file, scope=args.scope, tag=args.tag)
    elif args.command == "verify-restore":
        out = cmd_verify_restore(
            args.host,
            args.remote_path,
            args.key_file,
            snapshot_id=args.snapshot,
            sample_count=args.sample_count,
        )
    else:
        out = cmd_prune_tombstones(args.host, args.remote_path, args.key_file)

    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
