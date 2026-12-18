"""Sync memoryOs forget tombstones and manual exclusions for lake backups and warehouse rebuilds."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HOME = Path.home()
DEFAULT_MANIFEST_DIR = HOME / "data" / "aiCorpus" / "lake" / "manifest"
DEFAULT_MEMORY_CLI = (
    HOME / "projects" / "active" / "memoryOs" / "scripts" / "run_memory_gateway_cli.zsh"
)
FORGOTTEN_STATUSES = {"forgotten", "deleted", "tombstoned", "purged"}


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def query_memory_os_status(cli_path: Path = DEFAULT_MEMORY_CLI) -> dict[str, Any]:
    """Read memoryOs status via its sanctioned read-only CLI wrapper."""
    if not cli_path.exists():
        return {"available": False, "error": f"CLI missing: {cli_path}", "receipts": [], "counts": {}}
    try:
        proc = subprocess.run(
            [str(cli_path), "status", "--limit", "1000"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except Exception as exc:
        return {"available": False, "error": str(exc), "receipts": [], "counts": {}}
    if proc.returncode != 0:
        return {
            "available": False,
            "error": (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()[:300],
            "receipts": [],
            "counts": {},
        }
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {"available": False, "error": f"invalid JSON: {exc}", "receipts": [], "counts": {}}
    return {
        "available": True,
        "counts": payload.get("counts") or {},
        "receipts": payload.get("receipts") or [],
    }


def load_manual_exclusions(manifest_dir: Path = DEFAULT_MANIFEST_DIR) -> list[dict[str, Any]]:
    path = manifest_dir / "manualExclusions.jsonl"
    if not path.exists():
        return []
    items: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                items.append(obj)
        except json.JSONDecodeError:
            continue
    return items


def sync_tombstones(
    manifest_dir: Path = DEFAULT_MANIFEST_DIR,
    cli_path: Path = DEFAULT_MEMORY_CLI,
    query_memory_os: bool = True,
) -> dict[str, Any]:
    """Write canonical tombstones.json and backupExcludes.txt inside manifest_dir."""
    manifest_dir.mkdir(parents=True, exist_ok=True)

    tombstones_path = manifest_dir / "tombstones.json"
    prior_registry: dict[str, Any] = {}
    if tombstones_path.is_file():
        try:
            loaded = json.loads(tombstones_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prior_registry = loaded
        except Exception:
            prior_registry = {}

    memory_status = (
        query_memory_os_status(cli_path)
        if query_memory_os
        else {"available": False, "counts": {}, "receipts": []}
    )
    memory_available = bool(memory_status.get("available"))
    stale_memory_status = bool(query_memory_os and not memory_available)

    forgotten_turn_keys: list[str] = []
    forgotten_backend_ids: list[str] = []
    if memory_available:
        for rec in memory_status.get("receipts", []):
            if not isinstance(rec, dict):
                continue
            deletion_state = str(rec.get("deletionState") or "active").lower()
            status = str(rec.get("status") or "").lower()
            if deletion_state != "active" or status in FORGOTTEN_STATUSES:
                tk = rec.get("turnKey")
                if isinstance(tk, str) and tk:
                    forgotten_turn_keys.append(tk)
                for b in rec.get("backends") or []:
                    if isinstance(b, dict):
                        bid = b.get("backendId")
                        if isinstance(bid, str) and bid:
                            forgotten_backend_ids.append(bid)
    elif prior_registry:
        # Fail closed: never wipe prior verified exclusions when memoryOs status is unavailable.
        forgotten_turn_keys.extend(
            str(x) for x in (prior_registry.get("forgottenTurnKeys") or []) if isinstance(x, str) and x
        )
        forgotten_backend_ids.extend(
            str(x) for x in (prior_registry.get("forgottenBackendIds") or []) if isinstance(x, str) and x
        )

    manual = load_manual_exclusions(manifest_dir)
    session_ids: set[str] = set()
    event_ids: set[str] = set()
    path_patterns: set[str] = set()
    for entry in manual:
        if isinstance(entry.get("session_id"), str) and entry["session_id"].strip():
            session_ids.add(entry["session_id"].strip())
        if isinstance(entry.get("event_id"), str) and entry["event_id"].strip():
            event_ids.add(entry["event_id"].strip())
        if isinstance(entry.get("path_pattern"), str) and entry["path_pattern"].strip():
            path_patterns.add(entry["path_pattern"].strip())
        if isinstance(entry.get("turn_key"), str) and entry["turn_key"].strip():
            forgotten_turn_keys.append(entry["turn_key"].strip())

    registry = {
        "schemaVersion": 1,
        "syncedAtUtc": _now_utc(),
        "stale": stale_memory_status,
        "outboundReady": not stale_memory_status,
        "memoryOs": {
            "available": memory_available,
            "counts": memory_status.get("counts") or {},
            "error": memory_status.get("error"),
            "preservedPriorExclusions": bool(stale_memory_status and prior_registry),
        },
        "forgottenTurnKeys": sorted(set(forgotten_turn_keys)),
        "forgottenBackendIds": sorted(set(forgotten_backend_ids)),
        "excludedSessionIds": sorted(session_ids),
        "excludedEventIds": sorted(event_ids),
        "excludedPathPatterns": sorted(path_patterns),
    }

    tmp_json = manifest_dir / ".tombstones.json.tmp"
    tmp_json.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_json, tombstones_path)

    excludes_lines = [
        "# Auto-generated by corpus-warehouse/v2/lake/tombstones.py",
        ".DS_Store",
        "*.partial",
        "*.tmp",
    ]
    excludes_lines.extend(registry["excludedPathPatterns"])
    excludes_path = manifest_dir / "backupExcludes.txt"
    tmp_exc = manifest_dir / ".backupExcludes.txt.tmp"
    tmp_exc.write_text("\n".join(excludes_lines) + "\n", encoding="utf-8")
    os.replace(tmp_exc, excludes_path)

    return registry


def load_tombstones(manifest_dir: Path = DEFAULT_MANIFEST_DIR) -> dict[str, Any]:
    path = manifest_dir / "tombstones.json"
    if not path.exists():
        return sync_tombstones(manifest_dir=manifest_dir)
    return json.loads(path.read_text(encoding="utf-8"))


def apply_tombstones_to_duckdb(
    con: Any,
    manifest_dir: Path = DEFAULT_MANIFEST_DIR,
    sync_first: bool = True,
) -> dict[str, int]:
    """Delete any tombstoned sessions, events, or source paths from DuckDB `events` table."""
    registry = (
        sync_tombstones(manifest_dir=manifest_dir)
        if sync_first
        else load_tombstones(manifest_dir=manifest_dir)
    )

    session_ids = registry.get("excludedSessionIds") or []
    event_ids = registry.get("excludedEventIds") or []
    path_patterns = registry.get("excludedPathPatterns") or []
    turn_keys = registry.get("forgottenTurnKeys") or []

    before = con.execute("select count(*) from events").fetchone()[0]

    if session_ids:
        con.execute(
            "delete from events where session_id in (select unnest(?::varchar[]))",
            [session_ids],
        )
    if event_ids:
        con.execute(
            "delete from events where event_id in (select unnest(?::varchar[]))",
            [event_ids],
        )
    if path_patterns:
        for pat in path_patterns:
            like_pat = pat if "%" in pat else f"%{pat.replace('*', '%')}%"
            while "%%" in like_pat:
                like_pat = like_pat.replace("%%", "%")
            con.execute(
                "delete from events where lake_path like ?",
                [like_pat],
            )
    if turn_keys:
        con.execute(
            "delete from events where source_flags is not null and ("
            + " or ".join("contains(source_flags, ?)" for _ in turn_keys)
            + ")",
            turn_keys,
        )

    after = con.execute("select count(*) from events").fetchone()[0]
    return {
        "tombstoneCount": len(session_ids) + len(event_ids) + len(path_patterns) + len(turn_keys),
        "removedRows": int(before - after),
    }


if __name__ == "__main__":
    reg = sync_tombstones()
    print(json.dumps({
        "syncedAtUtc": reg["syncedAtUtc"],
        "memoryOsAvailable": reg["memoryOs"]["available"],
        "memoryOsCounts": reg["memoryOs"]["counts"],
        "forgottenTurnKeys": len(reg["forgottenTurnKeys"]),
        "excludedSessionIds": len(reg["excludedSessionIds"]),
        "excludedPathPatterns": len(reg["excludedPathPatterns"]),
    }, indent=2))
