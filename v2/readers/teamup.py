"""Teamup multi-agent runs and boards reader -> `warehouse/events/product=teamup/`.

Wraps `v2/readers/teamupDecoder.py` across:
  1. Live project `.teamup/` roots and rescued boards (`discover_teamup_roots()`).
  2. Lake snapshots (`lake/raw/*/macLive/teamupRuns/*` and `lake/raw/*/teamup/runs/*`).

Preserves all provider-emitted reasoning, tool calls, tool results, and opaque fields
verbatim (`INV-01` through `INV-06`) while deduplicating overlapping snapshots by
`event_id` so every Teamup event is counted once with clean gapless `seq` per session.
"""
from __future__ import annotations

import glob
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import EventWriter, LAKE_RAW, ROOT, lake_rel, list_snapshots
import teamupDecoder as td


def _clean_utf8(val: Any) -> Any:
    if isinstance(val, str):
        try:
            val.encode("utf-8")
            return val
        except UnicodeEncodeError:
            return val.encode("utf-8", "replace").decode("utf-8")
    return val


def _normalize_lake_path(raw_path: str | None, root: str | None = None) -> str:
    if not raw_path:
        return ""
    lake_root = os.path.abspath(os.path.join(root or ROOT, "lake"))
    abs_p = os.path.abspath(raw_path)
    if abs_p.startswith(lake_root + os.sep) or abs_p == lake_root:
        return lake_rel(abs_p, root=root)
    return raw_path


def discover_all_teamup_sources(
    *,
    lake_raw: str | None = None,
    include_live: bool = True,
) -> list[dict[str, Any]]:
    """Return ordered Teamup root descriptors from lake snapshots (newest first) + live roots."""
    sources: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    raw_base = lake_raw or LAKE_RAW
    # Walk lake snapshots newest-first so richer snapshots win ties cleanly.
    for snap in reversed(list_snapshots(raw_base)):
        snap_dir = os.path.join(raw_base, snap)
        candidates = [
            os.path.join(snap_dir, "macLive", "teamupRuns"),
            os.path.join(snap_dir, "teamup", "runs"),
        ]
        for runs_parent in candidates:
            if not os.path.isdir(runs_parent):
                continue
            for entry in sorted(os.listdir(runs_parent)):
                if entry.startswith(".") and entry != ".teamup__runs":
                    continue
                child = os.path.join(runs_parent, entry)
                if not os.path.isdir(child):
                    continue
                real = os.path.realpath(child)
                if real in seen_paths:
                    continue
                seen_paths.add(real)
                sources.append(
                    {
                        "source_kind": "lake_runs",
                        "snapshot": snap,
                        "root_path": child,
                    }
                )

    if include_live:
        for desc in td.discover_teamup_roots():
            rpath = desc.get("root_path")
            if not rpath or not os.path.exists(rpath):
                continue
            real = os.path.realpath(rpath)
            if real in seen_paths:
                continue
            seen_paths.add(real)
            sources.append(
                {
                    "source_kind": "live_or_rescued",
                    "snapshot": "",
                    "root_path": rpath,
                }
            )

    return sources


def _row_richness(row: dict[str, Any]) -> tuple[int, int, int]:
    """Prefer rows with lake provenance, more content, and a valid timestamp."""
    in_lake = 1 if (row.get("lake_path") or "").startswith("raw/") else 0
    has_ts = 1 if row.get("ts_utc") is not None else 0
    size = len(row.get("text") or "") + len(row.get("content_json") or "")
    return (size, has_ts, in_lake)


def collect_teamup_rows(
    sources: list[dict[str, Any]],
    *,
    root: str | None = None,
    host: str = "mac",
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Decode all discovered Teamup sources and deduplicate by event_id."""
    best_by_eid: dict[str, dict[str, Any]] = {}
    stats = {
        "sources_scanned": 0,
        "sources_decoded": 0,
        "sources_failed": 0,
        "raw_rows": 0,
        "unique_rows": 0,
        "sessions": 0,
    }

    for src in sources:
        stats["sources_scanned"] += 1
        rpath = src["root_path"]
        try:
            decoded = td.decode_teamup_root(rpath)
            rows = td.normalize_teamup_events_to_warehouse_rows(decoded, host=host)
        except Exception as exc:
            stats["sources_failed"] += 1
            print(f"[teamup] WARN skip {rpath}: {exc}", file=sys.stderr)
            continue

        stats["sources_decoded"] += 1
        stats["raw_rows"] += len(rows)
        norm_lp = _normalize_lake_path(decoded.get("root_path") or rpath, root=root)
        for row in rows:
            row["lake_path"] = norm_lp
            for key in ("text", "content_json", "source_flags", "session_title", "locator"):
                if key in row and row[key] is not None:
                    row[key] = _clean_utf8(row[key])
            ev_id = row["event_id"]
            prev = best_by_eid.get(ev_id)
            if prev is None or _row_richness(row) > _row_richness(prev):
                best_by_eid[ev_id] = row

    # Group by session_id and re-sequence cleanly (0..N-1) in chronological/original seq order.
    by_session: dict[str, list[dict[str, Any]]] = {}
    for row in best_by_eid.values():
        sid = row.get("session_id") or "unknown"
        by_session.setdefault(sid, []).append(row)

    ordered_rows: list[dict[str, Any]] = []
    for sid in sorted(by_session):
        sess_rows = by_session[sid]
        sess_rows.sort(
            key=lambda r: (
                r["ts_utc"].timestamp() if r.get("ts_utc") is not None else float("inf"),
                int(r.get("seq") or 0),
                r.get("event_id") or "",
            )
        )
        for idx, row in enumerate(sess_rows):
            row["seq"] = idx
            ordered_rows.append(row)

    stats["unique_rows"] = len(ordered_rows)
    stats["sessions"] = len(by_session)
    return ordered_rows, stats


def main() -> None:
    sources = discover_all_teamup_sources()
    rows, stats = collect_teamup_rows(sources)
    writer = EventWriter("teamup", preserve_history=False)
    try:
        for row in rows:
            writer.add(**row)
    finally:
        total = writer.close()
    print(
        f"[teamup] sources={stats['sources_decoded']}/{stats['sources_scanned']} "
        f"(failed={stats['sources_failed']}) sessions={stats['sessions']} "
        f"unique_rows={stats['unique_rows']} written={total}"
    )


if __name__ == "__main__":
    main()
