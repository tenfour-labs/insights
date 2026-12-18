#!/usr/bin/env python3
"""Clean-room Open-Source Release Exporter & Secret/PII Hygiene Gate for TenFour Insights.

Because the private development repository (`corpus-warehouse`) contains historical `reports/`
artifacts and personal corpus samples in its Git history, public open-source releases MUST be
exported into a fresh clean-history directory using this script.

Usage:
  v2/.venv/bin/python v2/bin/exportOssRelease.py --dry-run
  v2/.venv/bin/python v2/bin/exportOssRelease.py --out /path/to/tenfour-insights-oss
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import tarfile
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]

# Strictly allowlisted public source roots/files
ALLOWED_ROOT_FILES = (
    ".gitignore",
    "invariants.json",
)
ALLOWED_TREES = (
    "v2/analytics",
    "v2/benchmark",
    "v2/bin",
    "v2/build",
    "v2/capture",
    "v2/control",
    "v2/course/examples/houseStyleTask",
    "v2/inspector",
    "v2/lake",
    "v2/readers",
    "v2/studio",
    "v2/terminal",
    "v2/README.md",
    "v2/SECURITY.md",
    "v2/LICENSE",
    "v2/pyproject.toml",
    "v2/uv.lock",
    "gates/test_traceIntegrityInvariants.py",
)

# Documentation files mirrored into the clean-room repository root for GitHub discovery
ROOT_DOC_COPIES: tuple[tuple[str, str], ...] = (
    ("v2/README.md", "README.md"),
    ("v2/SECURITY.md", "SECURITY.md"),
    ("v2/LICENSE", "LICENSE"),
)

# Strictly excluded paths/globs inside allowed trees (commercial fonts, local venvs, private docs, junk)
EXCLUDED_PARTS = frozenset(
    {
        ".venv",
        ".venv-qwen4",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".playwright-cli",
        ".DS_Store",
        "app",
        "dist",
    }
)
EXCLUDED_EXTENSIONS = frozenset({".woff2", ".woff", ".otf", ".ttf", ".pyc", ".pyo", ".sqlite", ".sqlite3", ".duckdb"})
EXCLUDED_FILES = frozenset(
    {
        "v2/lake/com.tenfourlabs.tfinsights.capture.plist",
        "v2/lake/verifyRestoreDrill.py",
        "v2/lake/testVerifyRestoreDrill.py",
        "v2/readers/testAntigravity.py",
        "v2/readers/testTeamupDecoder.py",
    }
)

# High-confidence secret / credential / personal-path scanners
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("openai_project_key", re.compile(r"\bsk-(?:proj|live|svcacct)-[A-Za-z0-9_-]{20,}\b")),
    ("anthropic_api_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |ED25519 )?PRIVATE KEY-----")),
]
PERSONAL_PATH_RE = re.compile(r"/(?:Users|home)/(?!(?:<user>|example|tester|runner|alice)/)[A-Za-z0-9._-]+/")
UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")


def _is_synthetic_uuid(value: str) -> bool:
    low = value.lower()
    if len(set(low.replace("-", ""))) <= 4:
        return True
    return any(
        marker in low
        for marker in (
            "0000-0000",
            "0000-7000-8000-0000000000",
            "1111-2222-3333-4444",
        )
    )
# Unit test files containing intentional synthetic credential fixtures used to verify redaction/scrubbing
SYNTHETIC_SECRET_TEST_FILES = frozenset(
    {
        "v2/benchmark/testPrepareBenchmark.py",
        "v2/capture/testPassthroughLogger.py",
        "v2/studio/testRlvrEngine.py",
        "v2/studio/testStudioEngine.py",
    }
)


def _iter_release_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for rel in ALLOWED_ROOT_FILES:
        p = repo_root / rel
        if p.is_file():
            files.append(p)
    for rel in ALLOWED_TREES:
        p = repo_root / rel
        if p.is_file():
            if rel not in EXCLUDED_FILES:
                files.append(p)
        elif p.is_dir():
            for root, dirs, fnames in os.walk(p):
                dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_PARTS)
                for fn in sorted(fnames):
                    if fn in EXCLUDED_PARTS:
                        continue
                    fp = Path(root) / fn
                    if fp.suffix.lower() in EXCLUDED_EXTENSIONS:
                        continue
                    rel_s = fp.relative_to(repo_root).as_posix()
                    if rel_s in EXCLUDED_FILES:
                        continue
                    files.append(fp)
    return sorted(set(files))


def _public_bytes(path: Path, rel: str) -> bytes:
    raw = path.read_bytes()
    if rel == "invariants.json":
        manifest = json.loads(raw)
        manifest["policyOwner"] = "TenFour Insights OSS"
        manifest["ledgerPath"] = "~/data/aiCorpus/curated/modelIntegrityLedger.jsonl"
        manifest.pop("sourceAudit", None)
        manifest["crossRepoProtectedPaths"] = [
            re.sub(r"^/(?:Users|home)/[^/]+/", "~/", entry) for entry in manifest["crossRepoProtectedPaths"]
        ]
        return (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    if rel == "v2/readers/teamupDecoder.py":
        return UUID_RE.sub(
            lambda m: m.group(0) if _is_synthetic_uuid(m.group(0)) else "00000000-0000-0000-0000-000000000000",
            raw.decode("utf-8"),
        ).encode()
    if rel.startswith("v2/") and path.match("test*.py"):
        # Keep each fixture's platform while removing the local account name.
        return PERSONAL_PATH_RE.sub(
            lambda m: "/home/example/" if m[0].startswith("/home/") else "/Users/example/",
            raw.decode("utf-8"),
        ).encode()
    return raw


def scan_release_files(repo_root: Path, files: list[Path], *, preview: bool = False) -> dict[str, Any]:
    secret_hits: list[dict[str, Any]] = []
    personal_path_hits: list[dict[str, Any]] = []
    private_id_hits: list[dict[str, Any]] = []
    for fp in files:
        rel = fp.relative_to(repo_root).as_posix()
        raw = _public_bytes(fp, rel) if preview else fp.read_bytes()
        if b"\x00" in raw[:4096]:
            continue  # binary asset (png, etc.)
        text = raw.decode("utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), 1):
            if rel not in SYNTHETIC_SECRET_TEST_FILES:
                for pat_name, rx in SECRET_PATTERNS:
                    if rx.search(line):
                        secret_hits.append({"file": rel, "line": line_no, "pattern": pat_name})
            if PERSONAL_PATH_RE.search(line):
                personal_path_hits.append({"file": rel, "line": line_no})
            for uuid_val in UUID_RE.findall(line):
                if not _is_synthetic_uuid(uuid_val):
                    private_id_hits.append({"file": rel, "line": line_no, "id": uuid_val})
    return {
        "filesCount": len(files),
        "secretHits": secret_hits,
        "personalPathHits": personal_path_hits,
        "privateIdHits": private_id_hits,
        "cleanOfSecrets": len(secret_hits) == 0,
        "cleanOfPersonalPaths": len(personal_path_hits) == 0,
        "cleanOfPrivateIds": len(private_id_hits) == 0,
    }


def _archive_member(member: tarfile.TarInfo) -> tarfile.TarInfo:
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    return member


def export_release(repo_root: Path, out_dir: Path | None, *, dry_run: bool = False,
                   tarball: Path | None = None) -> dict[str, Any]:
    files = _iter_release_files(repo_root)
    if dry_run or out_dir is None:
        scan = scan_release_files(repo_root, files, preview=True)
        return {
            "ok": scan["cleanOfSecrets"] and scan["cleanOfPersonalPaths"] and scan["cleanOfPrivateIds"],
            "dryRun": True,
            **scan,
        }

    out = out_dir.resolve()
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError(f"Output directory already exists and is non-empty: {out}")
    if tarball is not None:
        tarball = tarball.absolute()
        if tarball.resolve().is_relative_to(out):
            raise ValueError("Choose an archive file outside the exported directory.")
        if tarball.exists() or tarball.is_symlink():
            raise FileExistsError(f"Choose a new archive path. File already exists: {tarball}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as temp:
        stage = Path(temp) / "release"
        for fp in files:
            rel = fp.relative_to(repo_root)
            dst = stage / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(_public_bytes(fp, rel.as_posix()))
            shutil.copymode(fp, dst)
        docs = []
        for src, name in ROOT_DOC_COPIES:
            shutil.copy2(stage / src, stage / name)
            docs.append(name)

        published = sorted(p for p in stage.rglob("*") if p.is_file())
        scan = scan_release_files(stage, published)
        if not scan["cleanOfSecrets"] or not scan["cleanOfPersonalPaths"] or not scan["cleanOfPrivateIds"]:
            return {"ok": False, "error": "Secrets, personal paths, or private IDs detected in release files", **scan}

        if tarball is None:
            os.replace(stage, out)
        else:
            tarball.parent.mkdir(parents=True, exist_ok=True)
            # Finish the archive from the scanned files before publishing either output.
            with tempfile.TemporaryDirectory(dir=tarball.parent) as archive_dir:
                pending = Path(archive_dir) / "release.tar.gz"
                with tarfile.open(pending, "w:gz") as archive:
                    for path in published:
                        archive.add(path, arcname=path.relative_to(stage).as_posix(), filter=_archive_member)
                os.replace(stage, out)
                try:
                    # Publish the complete gzip stream without replacing an existing file.
                    os.link(pending, tarball)
                except OSError:
                    os.replace(out, stage)
                    raise

    return {
        "ok": True,
        "dryRun": False,
        "outDir": str(out),
        "rootDocsCopied": docs,
        "tarball": str(tarball) if tarball else None,
        **scan,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export clean-room TenFour Insights OSS release tree.")
    ap.add_argument("--dry-run", action="store_true", help="Scan candidate release files without writing.")
    ap.add_argument("--out", type=Path, default=None, help="Destination directory for clean OSS export.")
    ap.add_argument("--tarball", type=Path, help="Write the same files to a gzip tar archive outside --out.")
    ap.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = ap.parse_args(argv)
    if args.tarball and not args.out:
        ap.error("--tarball requires --out")
    try:
        res = export_release(REPO_ROOT, args.out, dry_run=args.dry_run or args.out is None, tarball=args.tarball)
    except (ValueError, FileExistsError) as exc:
        ap.error(str(exc))
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(
            f"[exportOssRelease] files={res['filesCount']} secrets={len(res['secretHits'])} "
            f"runtimePersonalPaths={len(res['personalPathHits'])} privateIds={len(res['privateIdHits'])} ok={res['ok']}"
        )
        for h in res["secretHits"][:10]:
            print(f"  SECRET: {h['file']}:{h['line']} ({h['pattern']})")
        for h in res["personalPathHits"][:15]:
            print(f"  PATH:   {h['file']}:{h['line']}")
        for h in res["privateIdHits"][:15]:
            print(f"  ID:     {h['file']}:{h['line']} ({h['id']})")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
