"""Deterministic cryptographic integrity & anti-tamper verifier for the raw logs archive.

Protects ~/data/aiCorpus/lake/ against retroactive edits, silent deletions, file injection,
re-encryption, or permission weakening of captured reasoning traces and prompt logs.

Read-only by default:
  python3 v2/lake/verifyArchiveIntegrity.py --reasoning-only
  python3 v2/lake/verifyArchiveIntegrity.py --full
  python3 v2/lake/verifyArchiveIntegrity.py --snapshot 20261213_daily --json

Owner-invoked hardening modes (never executed automatically by checks):
  python3 v2/lake/verifyArchiveIntegrity.py --write-seal-chain
  python3 v2/lake/verifyArchiveIntegrity.py --apply-uchg --snapshot <name>
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_LAKE_DIR = Path.home() / "data" / "aiCorpus" / "lake"
REASONING_SOURCE_MARKERS = (
    "claudeProjects",
    "claudeDesktopLocalAgentSessions",
    "claudeDesktopCodeSessions",
    "codexSessions",
    "codexArchivedSessions",
    "antigravity",
    "gemini",
    "hermes",
    "grokSessions",
    "teamupRuns",
    "teamupBoards",
    "passthroughJournals",
    "skydiveTasks",
    "skydiveActivity.sqlite",
    "skysightSegments",
    "skydiveApprovals",
    "skydiveAnalytics.sqlite",
    "skysightSettings.json",
    "skydivePreferences.plist",
    "openaiAccountExports",
    "anthropicAccountExports",
    "downloadedExports",
)
IGNORED_ARCHIVE_FILES = frozenset({".DS_Store", "manifest.json"})
UF_IMMUTABLE = getattr(stat, "UF_IMMUTABLE", 0x00000002)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_seal_link(
    *,
    prev_seal_sha256: str,
    snapshot: str,
    manifest_sha256: str,
    snapshot_manifest_sha256: str,
) -> str:
    payload = json.dumps(
        {
            "prevSealSha256": prev_seal_sha256,
            "snapshot": snapshot,
            "manifestSha256": manifest_sha256,
            "snapshotManifestSha256": snapshot_manifest_sha256,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256_text(payload)


def is_reasoning_archive_path(lake_path: str) -> bool:
    return any(marker in lake_path for marker in REASONING_SOURCE_MARKERS)


def has_uchg(st: os.stat_result) -> bool:
    flags = getattr(st, "st_flags", 0)
    return bool(flags & UF_IMMUTABLE)


def parse_sha256sums(sums_path: Path) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    if not sums_path.is_file():
        return entries
    for raw in sums_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            entries.append((parts[0].strip(), parts[1].strip()))
    return entries


def append_seal_chain_entry(
    lake_dir: Path,
    snapshot: str,
    *,
    captured_at_utc: str | None = None,
) -> dict[str, Any]:
    """Append one hash-chained seal record to lake/manifest/archiveSealChain.jsonl."""
    manifest_dir = lake_dir / "manifest"
    files_manifest = manifest_dir / f"files{snapshot}.jsonl"
    snap_manifest = lake_dir / "raw" / snapshot / "manifest.json"
    chain_path = manifest_dir / "archiveSealChain.jsonl"

    if not files_manifest.is_file():
        raise FileNotFoundError(f"Missing files manifest: {files_manifest}")

    manifest_dir.mkdir(parents=True, exist_ok=True)
    lock_path = manifest_dir / "archiveSealChain.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            prev_seal = "GENESIS"
            existing_snaps: set[str] = set()
            if chain_path.is_file():
                for line in chain_path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    prev_seal = str(rec.get("sealSha256") or prev_seal)
                    if rec.get("snapshot"):
                        existing_snaps.add(str(rec["snapshot"]))
            if snapshot in existing_snaps:
                return {"skipped": True, "snapshot": snapshot}

            m_sha = sha256_file(files_manifest)
            sm_sha = sha256_file(snap_manifest) if snap_manifest.is_file() else "NONE"
            seal_sha = compute_seal_link(
                prev_seal_sha256=prev_seal,
                snapshot=snapshot,
                manifest_sha256=m_sha,
                snapshot_manifest_sha256=sm_sha,
            )
            entry = {
                "snapshot": snapshot,
                "sealedAtUtc": captured_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "prevSealSha256": prev_seal,
                "manifestFile": files_manifest.name,
                "manifestSha256": m_sha,
                "snapshotManifestSha256": sm_sha,
                "sealSha256": seal_sha,
            }
            with chain_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            return entry
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def verify_seal_chain(lake_dir: Path) -> tuple[list[str], int]:
    """Verify every hash-chain link in lake/manifest/archiveSealChain.jsonl."""
    violations: list[str] = []
    manifest_dir = lake_dir / "manifest"
    chain_path = manifest_dir / "archiveSealChain.jsonl"
    if not chain_path.is_file():
        return violations, 0

    prev_expected = "GENESIS"
    count = 0
    for lineno, raw in enumerate(chain_path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        count += 1
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            violations.append(f"[CHAIN-TAMPER] {chain_path}:{lineno}: invalid JSON ({exc})")
            continue
        snap = str(rec.get("snapshot") or "")
        got_prev = str(rec.get("prevSealSha256") or "")
        if got_prev != prev_expected:
            violations.append(
                f"[CHAIN-TAMPER] {chain_path}:{lineno} ({snap}): prevSealSha256 mismatch "
                f"(expected {prev_expected[:12]}, got {got_prev[:12]})"
            )
        m_file = manifest_dir / str(rec.get("manifestFile") or f"files{snap}.jsonl")
        if not m_file.is_file():
            violations.append(f"[MANIFEST-MISSING] {m_file} referenced by seal chain is missing")
            prev_expected = str(rec.get("sealSha256") or prev_expected)
            continue
        live_m_sha = sha256_file(m_file)
        if live_m_sha != rec.get("manifestSha256"):
            violations.append(
                f"[MANIFEST-TAMPER] {m_file}: live sha256 {live_m_sha[:12]} != chained {str(rec.get('manifestSha256'))[:12]}"
            )
        snap_m = lake_dir / "raw" / snap / "manifest.json"
        live_sm_sha = sha256_file(snap_m) if snap_m.is_file() else "NONE"
        if live_sm_sha != rec.get("snapshotManifestSha256"):
            violations.append(
                f"[MANIFEST-TAMPER] {snap_m}: live sha256 {live_sm_sha[:12]} != chained {str(rec.get('snapshotManifestSha256'))[:12]}"
            )
        recomputed = compute_seal_link(
            prev_seal_sha256=got_prev,
            snapshot=snap,
            manifest_sha256=str(rec.get("manifestSha256") or ""),
            snapshot_manifest_sha256=str(rec.get("snapshotManifestSha256") or ""),
        )
        if recomputed != rec.get("sealSha256"):
            violations.append(
                f"[CHAIN-TAMPER] {chain_path}:{lineno} ({snap}): sealSha256 does not match payload digest"
            )
        prev_expected = str(rec.get("sealSha256") or "")
    return violations, count


def verify_archive(
    lake_dir: Path = DEFAULT_LAKE_DIR,
    *,
    snapshot_filter: str | None = None,
    mode: str = "reasoning",
    sample_limit: int = 0,
    require_uchg: bool = False,
) -> dict[str, Any]:
    """Deterministically verify manifests, SHA-256 hashes, immutability, and absence of tampering.

    Modes:
      - "manifests": verify SHA256SUMS, seal chain, permissions, and snapshot inventory only.
      - "reasoning": verify manifests + re-hash all reasoning/transcript/export files (or sample_limit).
      - "full": verify manifests + re-hash EVERY file across selected snapshots + detect untracked files.
    """
    lake_dir = Path(lake_dir)
    raw_dir = lake_dir / "raw"
    manifest_dir = lake_dir / "manifest"
    sums_path = manifest_dir / "SHA256SUMS"

    violations: list[str] = []
    warnings: list[str] = []
    snapshots_report: list[dict[str, Any]] = []

    if not raw_dir.is_dir():
        return {
            "ok": False,
            "lakeDir": str(lake_dir),
            "violations": [f"[ARCHIVE-MISSING] raw archive directory not found: {raw_dir}"],
            "warnings": [],
            "snapshots": [],
        }

    # 1. Verify SHA256SUMS against live manifest files
    sums_entries = parse_sha256sums(sums_path)
    sums_by_file: dict[str, str] = {}
    if not sums_entries:
        violations.append(f"[MANIFEST-MISSING] {sums_path} is missing or empty")
    for expected_sha, fname in sums_entries:
        sums_by_file[fname] = expected_sha
        fpath = manifest_dir / fname
        if not fpath.is_file():
            violations.append(f"[MANIFEST-MISSING] {fpath} listed in SHA256SUMS does not exist")
            continue
        actual_sha = sha256_file(fpath)
        if actual_sha != expected_sha:
            violations.append(
                f"[MANIFEST-TAMPER] {fpath}: sha256 {actual_sha} != SHA256SUMS {expected_sha}"
            )
        st = fpath.stat()
        if st.st_mode & 0o222:
            violations.append(f"[ARCHIVE-WRITABLE] manifest file is writable: {fpath} (mode {oct(st.st_mode & 0o777)})")

    # 2. Verify cryptographic seal chain if present
    chain_violations, chain_links = verify_seal_chain(lake_dir)
    violations.extend(chain_violations)

    # 3. Inspect every snapshot directory under raw/
    snap_dirs = sorted(p for p in raw_dir.iterdir() if p.is_dir())
    if snapshot_filter:
        snap_dirs = [p for p in snap_dirs if p.name == snapshot_filter]
        if not snap_dirs:
            violations.append(f"[ARCHIVE-MISSING] requested snapshot not found: {snapshot_filter}")

    files_hashed_total = 0
    files_verified_ok = 0

    for snap_dir in snap_dirs:
        snap_name = snap_dir.name
        snap_st = snap_dir.stat()
        snap_writable = bool(snap_st.st_mode & 0o222)
        snap_uchg = has_uchg(snap_st)
        m_name = f"files{snap_name}.jsonl"
        m_path = manifest_dir / m_name

        snap_info: dict[str, Any] = {
            "snapshot": snap_name,
            "manifestPresent": m_path.is_file(),
            "inSha256Sums": m_name in sums_by_file,
            "writable": snap_writable,
            "uchgLocked": snap_uchg,
            "manifestRows": 0,
            "filesHashed": 0,
            "filesOk": 0,
            "tamperedCount": 0,
            "missingCount": 0,
            "untrackedCount": 0,
        }

        if snap_writable:
            violations.append(
                f"[ARCHIVE-WRITABLE] snapshot directory is writable: {snap_dir} (mode {oct(snap_st.st_mode & 0o777)})"
            )
        if require_uchg and not snap_uchg:
            violations.append(f"[ARCHIVE-UNLOCKED] snapshot lacks macOS UF_IMMUTABLE (uchg) flag: {snap_dir}")
        elif not snap_uchg and not snap_writable:
            warnings.append(f"Snapshot {snap_name} is chmod read-only but not yet locked with chflags uchg.")

        if not m_path.is_file():
            violations.append(f"[UNMANIFESTED-SNAPSHOT] snapshot {snap_name} has no manifest {m_path}")
            snapshots_report.append(snap_info)
            continue
        if m_name not in sums_by_file:
            violations.append(f"[MANIFEST-UNTRACKED] {m_name} is missing from {sums_path}")

        manifest_paths: set[str] = set()
        rows: list[dict[str, Any]] = []
        with m_path.open("r", encoding="utf-8", errors="replace") as fh:
            for lineno, raw in enumerate(fh, 1):
                line = raw.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as exc:
                    violations.append(f"[MANIFEST-TAMPER] {m_path}:{lineno}: invalid JSON ({exc})")
                    continue
                lp = str(rec.get("lakePath") or "")
                if lp:
                    manifest_paths.add(lp)
                rows.append(rec)

        snap_info["manifestRows"] = len(rows)

        if mode in ("reasoning", "full"):
            check_rows = rows if mode == "full" else [r for r in rows if is_reasoning_archive_path(str(r.get("lakePath") or ""))]
            if sample_limit > 0 and len(check_rows) > sample_limit:
                # Deterministic evenly-spaced stride sample across the manifest
                stride = max(1, len(check_rows) // sample_limit)
                check_rows = check_rows[::stride][:sample_limit]

            for rec in check_rows:
                lp = str(rec.get("lakePath") or "")
                if not lp or "error" in rec:
                    continue
                fpath = lake_dir / lp
                if not fpath.is_file():
                    snap_info["missingCount"] += 1
                    violations.append(f"[ARCHIVE-MISSING] sealed file deleted or missing: {fpath}")
                    continue
                st = fpath.stat()
                perm_st = fpath.lstat() if fpath.is_symlink() else st
                if perm_st.st_mode & 0o222:
                    violations.append(f"[ARCHIVE-WRITABLE] sealed file is writable: {fpath}")
                if require_uchg and not has_uchg(perm_st):
                    violations.append(f"[ARCHIVE-UNLOCKED] sealed file lacks uchg flag: {fpath}")

                expected_bytes = rec.get("bytes")
                expected_sha = rec.get("sha256")
                snap_info["filesHashed"] += 1
                files_hashed_total += 1

                if expected_bytes is not None and st.st_size != int(expected_bytes):
                    snap_info["tamperedCount"] += 1
                    violations.append(
                        f"[ARCHIVE-TAMPER] byte size changed for {lp}: expected {expected_bytes}, got {st.st_size}"
                    )
                    continue
                if expected_sha:
                    actual_sha = sha256_file(fpath)
                    if actual_sha != expected_sha:
                        snap_info["tamperedCount"] += 1
                        violations.append(
                            f"[ARCHIVE-TAMPER] SHA-256 mismatch (retroactive edit or re-encryption) for {lp}: "
                            f"expected {expected_sha[:16]}..., got {actual_sha[:16]}..."
                        )
                        continue
                snap_info["filesOk"] += 1
                files_verified_ok += 1

        # In full mode, verify no untracked / injected files were dropped inside the sealed snapshot
        if mode == "full":
            for root_p, _, fnames in os.walk(snap_dir):
                for fname in fnames:
                    if fname in IGNORED_ARCHIVE_FILES:
                        continue
                    full_p = Path(root_p) / fname
                    if full_p.is_symlink():
                        continue
                    rel_lake = str(full_p.relative_to(lake_dir))
                    if rel_lake not in manifest_paths:
                        snap_info["untrackedCount"] += 1
                        violations.append(f"[ARCHIVE-UNTRACKED] unlisted file inside sealed snapshot: {rel_lake}")

        snapshots_report.append(snap_info)

    return {
        "ok": len(violations) == 0,
        "lakeDir": str(lake_dir),
        "mode": mode,
        "requireUchg": require_uchg,
        "sha256SumsEntries": len(sums_entries),
        "sealChainLinks": chain_links,
        "filesHashedTotal": files_hashed_total,
        "filesVerifiedOk": files_verified_ok,
        "violationCount": len(violations),
        "violations": violations,
        "warnings": warnings,
        "snapshots": snapshots_report,
    }


def apply_uchg_seal(lake_dir: Path, snapshot: str | None = None) -> dict[str, Any]:
    """Explicit owner-invoked OS immutability lock: chmod -R a-w + chflags -R uchg."""
    targets: list[Path] = []
    if snapshot:
        snap_dir = lake_dir / "raw" / snapshot
        if not snap_dir.is_dir():
            raise FileNotFoundError(f"Snapshot directory not found: {snap_dir}")
        targets.append(snap_dir)
        m_file = lake_dir / "manifest" / f"files{snapshot}.jsonl"
        if m_file.is_file():
            targets.append(m_file)
    else:
        for p in sorted((lake_dir / "raw").iterdir()):
            if p.is_dir():
                targets.append(p)
        for mf in sorted((lake_dir / "manifest").glob("files*.jsonl")):
            targets.append(mf)

    sealed: list[str] = []
    for target in targets:
        if target.is_dir():
            subprocess.run(["chmod", "-R", "a-w", str(target)], check=True)
            subprocess.run(["chflags", "-R", "uchg", str(target)], check=True)
        else:
            os.chmod(target, 0o444)
            subprocess.run(["chflags", "uchg", str(target)], check=True)
        sealed.append(str(target))
    return {"ok": True, "sealedCount": len(sealed), "sealed": sealed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify raw logs archive cryptographic integrity and immutability.")
    parser.add_argument("--lake-dir", default=str(DEFAULT_LAKE_DIR), help="Path to aiCorpus/lake directory")
    parser.add_argument("--snapshot", default=None, help="Verify only one snapshot name")
    parser.add_argument("--mode", choices=("manifests", "reasoning", "full"), default="reasoning")
    parser.add_argument("--sample", type=int, default=0, help="Optional deterministic stride sample per snapshot")
    parser.add_argument("--require-uchg", action="store_true", help="Fail if macOS chflags uchg is not set")
    parser.add_argument("--write-seal-chain", action="store_true", help="Write/update archiveSealChain.jsonl for all manifested snapshots")
    parser.add_argument("--apply-uchg", action="store_true", help="Owner action: lock sealed snapshots with chmod a-w + chflags uchg")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    args = parser.parse_args(argv)

    lake_dir = Path(args.lake_dir)
    if args.write_seal_chain:
        entries = []
        for _, fname in parse_sha256sums(lake_dir / "manifest" / "SHA256SUMS"):
            if fname.startswith("files") and fname.endswith(".jsonl"):
                snap = fname[len("files") : -len(".jsonl")]
                entries.append(append_seal_chain_entry(lake_dir, snap))
        print(json.dumps({"ok": True, "entries": entries}, indent=2))
        return 0

    if args.apply_uchg:
        res = apply_uchg_seal(lake_dir, snapshot=args.snapshot)
        print(json.dumps(res, indent=2))
        return 0

    report = verify_archive(
        lake_dir,
        snapshot_filter=args.snapshot,
        mode=args.mode,
        sample_limit=args.sample,
        require_uchg=args.require_uchg,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        status = "PASSED" if report["ok"] else "FAILED"
        print(
            f"[verifyArchiveIntegrity] {status} | mode={report['mode']} | "
            f"snapshots={len(report['snapshots'])} | hashed={report['filesHashedTotal']} | "
            f"ok={report['filesVerifiedOk']} | violations={report['violationCount']}"
        )
        for v in report["violations"][:30]:
            print("  VIOLATION:", v)
        if report["violationCount"] > 30:
            print(f"  ... ({report['violationCount'] - 30} more violations)")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
