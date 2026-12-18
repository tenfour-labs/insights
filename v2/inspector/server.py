"""High-speed read-only Corpus Inspector API + static UI server.

Queries ~/data/aiCorpus/warehouse/corpus.duckdb strictly read-only via per-thread
DuckDB cursors, overlays external label sets (sample200, dryRun10, etc.) and
benchmarkV1 provenance in memory, and stores Darrell's personal review tags/notes
in a separate SQLite database (~/data/aiCorpus/warehouse/inspectorNotes.sqlite).

Run:
  cd ~/projects/active/corpus-warehouse/v2 && uv run python inspector/server.py
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import json
import mimetypes
import os
import secrets
import select
import socket
import sqlite3
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import duckdb

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))
from analytics import observabilityEngine  # noqa: E402
from studio import rlvrEngine  # noqa: E402
from studio import studioEngine  # noqa: E402
from studio import taskWorkbench  # noqa: E402
import liveSessionsApi  # noqa: E402
import liveTeamupApi  # noqa: E402
import skydiveApi  # noqa: E402
import teamupApi  # noqa: E402

DEFAULT_DB = Path(os.environ.get("TF_WAREHOUSE_DB") or os.path.expanduser("~/data/aiCorpus/warehouse/corpus.duckdb"))
DEFAULT_LABELS_DIR = Path(os.environ.get("TF_LABELS_DIR") or os.path.expanduser("~/data/aiCorpus/warehouse/labels"))
DEFAULT_BENCHMARK_DIR = Path(os.environ.get("TF_BENCHMARK_DIR") or os.path.expanduser("~/data/aiCorpus/exports/benchmarkV1"))
DEFAULT_NOTES_DB = Path(os.environ.get("TF_NOTES_DB") or os.path.expanduser("~/data/aiCorpus/warehouse/inspectorNotes.sqlite"))
DEFAULT_DIST_DIR = HERE / "dist"

SECURITY_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "object-src 'none'"
)


def _iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return val.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(val)


def _json_maybe(raw: Any) -> Any:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return raw


def _multi_param(qs: dict[str, list[str]], key: str) -> list[str]:
    vals: list[str] = []
    for item in qs.get(key, []):
        for part in item.split(","):
            s = part.strip()
            if s:
                vals.append(s)
    return vals


def _first_param(qs: dict[str, list[str]], key: str, default: str = "") -> str:
    arr = qs.get(key)
    if not arr:
        return default
    return arr[0].strip()


def _int_param(qs: dict[str, list[str]], key: str, default: int, lo: int, hi: int) -> int:
    raw = _first_param(qs, key, "")
    if not raw:
        return default
    try:
        return max(lo, min(hi, int(raw)))
    except ValueError:
        return default


def _opt_int(qs: dict[str, list[str]], key: str) -> int | None:
    raw = _first_param(qs, key, "")
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _snapshot_from_lake(lake_path: str | None) -> str:
    if not lake_path:
        return ""
    parts = [p for p in lake_path.split("/") if p]
    if len(parts) >= 2 and parts[0] == "raw":
        return parts[1]
    return parts[0] if parts else ""


def _sql_snapshot_expr(col: str) -> str:
    return f"CASE WHEN split_part(coalesce({col},''), '/', 1) = 'raw' THEN split_part(coalesce({col},''), '/', 2) ELSE split_part(coalesce({col},''), '/', 1) END"


# ---------------------------------------------------------------------------
# All-time event histogram (GET /api/events/histogram)
# ---------------------------------------------------------------------------

HISTOGRAM_PROVIDERS: tuple[str, ...] = ("claude", "codex", "gemini", "hermes", "other")
HISTOGRAM_BUCKETS: tuple[str, ...] = ("week", "month")

# Fixed order. Each category uses the same kind/role filter as the Logs view.
HISTOGRAM_KIND_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("prompts", "Prompts"),
    ("replies", "Replies"),
    ("reasoning", "Reasoning"),
    ("toolCalls", "Tool calls"),
    ("toolResults", "Tool results"),
    ("system", "System"),
    ("meta", "Meta"),
)
HISTOGRAM_KIND_IDS: tuple[str, ...] = tuple(cid for cid, _ in HISTOGRAM_KIND_CATEGORIES)
_HISTOGRAM_SYSTEM_KINDS = frozenset({"system_prompt", "context_injection", "compaction_summary"})
_EPOCH_DATE = date(1970, 1, 1)

# One pass over events: UTC day number (NULL for events without a timestamp) per
# product, kind, and role. epoch() reads the true instant, so the day boundary is
# UTC whatever the DuckDB session time zone is.
_HISTOGRAM_BASE_SQL = """
    SELECT product, kind, role,
           CAST(floor(epoch(ts_utc) / 86400) AS INTEGER) AS utc_day,
           count(*) AS n,
           min(ts_utc) AS first_ts,
           max(ts_utc) AS last_ts
    FROM events
    GROUP BY 1, 2, 3, 4
"""

_HISTOGRAM_HUMAN_MESSAGES_SQL = """
    SELECT product, 'message' AS kind, 'user' AS role,
           CAST(floor(epoch(ts_utc) / 86400) AS INTEGER) AS utc_day,
           count(*) AS n,
           min(ts_utc) AS first_ts,
           max(ts_utc) AS last_ts
    FROM human_messages
    GROUP BY 1, 4
"""

_HISTOGRAM_ALL_DECISIONS_SQL = """
    SELECT e.product, 'message' AS kind, 'user' AS role,
           CAST(floor(epoch(e.ts_utc) / 86400) AS INTEGER) AS utc_day,
           count(*) AS n,
           min(e.ts_utc) AS first_ts,
           max(e.ts_utc) AS last_ts
    FROM human_decisions d
    JOIN events e USING (event_id)
    GROUP BY 1, 4
"""

HISTOGRAM_SCOPES: dict[str, str] = {
    "events": _HISTOGRAM_BASE_SQL,
    "human_messages": _HISTOGRAM_HUMAN_MESSAGES_SQL,
    "all_decisions": _HISTOGRAM_ALL_DECISIONS_SQL,
}


def _normalize_utc_ts(raw: str, *, end_exclusive: bool = False) -> tuple[str, bool]:
    """Normalize a bare YYYY-MM-DD or ISO string into an explicit UTC TIMESTAMPTZ literal.

    Returns (iso_utc_string, is_exclusive_upper_bound). Bare date strings always interpret as UTC
    calendar days using half-open [YYYY-MM-DDT00:00:00Z, nextDayT00:00:00Z) so fractional seconds
    and non-UTC local DuckDB timezones never shift or drop boundary rows.
    """
    s = raw.strip()
    if len(s) == 10 and "T" not in s and " " not in s:
        try:
            d = date.fromisoformat(s)
            if end_exclusive:
                return f"{(d + timedelta(days=1)).isoformat()}T00:00:00Z", True
            return f"{d.isoformat()}T00:00:00Z", False
        except ValueError:
            pass
    if "T" in s and not (s.endswith("Z") or s.endswith("z") or "+" in s[10:] or "-" in s[10:]):
        s = s + "Z"
    return s, False


def _append_utc_date_bounds(
    from_col: str,
    to_col: str,
    date_from: str,
    date_to: str,
    where: list[str],
    params: list[Any],
) -> None:
    if date_from:
        iso_from, _ = _normalize_utc_ts(date_from, end_exclusive=False)
        where.append(f"{from_col} >= CAST(? AS TIMESTAMPTZ)")
        params.append(iso_from)
    if date_to:
        iso_to, exclusive = _normalize_utc_ts(date_to, end_exclusive=True)
        op = "<" if exclusive else "<="
        where.append(f"{to_col} {op} CAST(? AS TIMESTAMPTZ)")
        params.append(iso_to)


def provider_family(product: str | None) -> str:
    """Map a warehouse product to its provider family.

    Mirrors getProductBrand in web/src/brandAssets.ts, in the same order.
    """
    p = (product or "").lower()
    if p in ("chatgpt", "openai", "skydive", "skysight") or p.startswith("skydive"):
        return "codex"
    if p.startswith("codex"):
        return "codex"
    if p in ("claudeai", "claudeweb"):
        return "claude"
    if p == "cowork":
        return "claude"
    if p.startswith("claude") or p == "anthropic":
        return "claude"
    if p in ("hermes", "openclaw"):
        return "hermes"
    if "gemini" in p or "antigravity" in p or p in ("agy", "google"):
        return "gemini"
    return "other"


def event_kind_category(kind: str | None, role: str | None) -> str | None:
    """Return the Logs category id for an event, or None when it is outside the seven."""
    if kind == "message":
        if role == "user":
            return "prompts"
        if role == "assistant":
            return "replies"
        return None
    if kind == "thinking":
        return "reasoning"
    if kind == "tool_call":
        return "toolCalls"
    if kind == "tool_result":
        return "toolResults"
    if kind in _HISTOGRAM_SYSTEM_KINDS:
        return "system"
    if kind == "meta":
        return "meta"
    return None


def histogram_bucket_start(day: date, bucket: str) -> date:
    """Monday of the week, or the first of the month, that holds `day`."""
    if bucket == "month":
        return day.replace(day=1)
    return day - timedelta(days=day.weekday())


def contiguous_bucket_starts(first: date, last: date, bucket: str) -> list[date]:
    """Every bucket start from the one holding `first` to the one holding `last`, with no gaps."""
    start = histogram_bucket_start(first, bucket)
    end = histogram_bucket_start(last, bucket)
    out: list[date] = []
    cur = start
    while cur <= end:
        out.append(cur)
        if bucket == "month":
            cur = date(cur.year + 1, 1, 1) if cur.month == 12 else date(cur.year, cur.month + 1, 1)
        else:
            cur = cur + timedelta(days=7)
    return out


def build_events_histogram(rows: Any, bucket: str, kind: str | None) -> dict[str, Any]:
    """Fold (product, kind, role, utc_day, count, first_ts, last_ts) rows into the histogram payload.

    Every event lands in exactly one provider series bucket or in the untimed bin.
    The time axis always spans the whole corpus, so a `kind` scope keeps the same axis.
    """
    rows = list(rows)
    timed_days = [int(r[3]) for r in rows if r[3] is not None]
    starts: list[date] = []
    if timed_days:
        starts = contiguous_bucket_starts(
            _EPOCH_DATE + timedelta(days=min(timed_days)),
            _EPOCH_DATE + timedelta(days=max(timed_days)),
            bucket,
        )
    index = {d: i for i, d in enumerate(starts)}

    series = {fam: [0] * len(starts) for fam in HISTOGRAM_PROVIDERS}
    untimed = {fam: 0 for fam in HISTOGRAM_PROVIDERS}
    kind_counts = {cid: 0 for cid in HISTOGRAM_KIND_IDS}
    other_kinds: Counter[tuple[str, str]] = Counter()
    total = 0
    first_ts: Any = None
    last_ts: Any = None

    for product, ev_kind, ev_role, utc_day, n, row_first, row_last in rows:
        n = int(n)
        category = event_kind_category(ev_kind, ev_role)
        if category is None:
            other_kinds[(ev_kind or "", ev_role or "")] += n
        else:
            kind_counts[category] += n
        if kind is not None and category != kind:
            continue
        total += n
        fam = provider_family(product)
        if utc_day is None:
            untimed[fam] += n
            continue
        day = _EPOCH_DATE + timedelta(days=int(utc_day))
        series[fam][index[histogram_bucket_start(day, bucket)]] += n
        if row_first is not None and (first_ts is None or row_first < first_ts):
            first_ts = row_first
        if row_last is not None and (last_ts is None or row_last > last_ts):
            last_ts = row_last

    other_values = sorted(other_kinds.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))
    return {
        "bucket": bucket,
        "kind": kind,
        "bucketStarts": [d.isoformat() for d in starts],
        "providers": series,
        "providerTotals": {fam: sum(vals) for fam, vals in series.items()},
        "maxBucketCount": max((max(vals) for vals in series.values() if vals), default=0),
        "untimed": {"total": sum(untimed.values()), "providers": untimed},
        "kinds": [
            {"id": cid, "label": label, "count": kind_counts[cid]}
            for cid, label in HISTOGRAM_KIND_CATEGORIES
        ],
        "otherKinds": {
            "count": sum(other_kinds.values()),
            "values": [
                {"kind": k, "role": r, "count": c} for (k, r), c in other_values[:12]
            ],
        },
        "totalEvents": total,
        "firstTs": _iso(first_ts),
        "lastTs": _iso(last_ts),
    }


class NotesStore:
    """Thread-safe personal review overrides, tags & notes persisted separately from corpus.duckdb."""

    VALID_AUTHORS = {"", "darrell", "notDarrell", "unsure"}
    VALID_CURATION = {"", "include", "exclude"}

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.path), timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL;")
        return con

    def _init_db(self) -> None:
        with self._lock, contextlib.closing(self._connect()) as con:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS inspector_notes (
                    target_type TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    verdict TEXT NOT NULL DEFAULT '',
                    author_override TEXT NOT NULL DEFAULT '',
                    sft_status TEXT NOT NULL DEFAULT '',
                    eval_status TEXT NOT NULL DEFAULT '',
                    rule_bug INTEGER NOT NULL DEFAULT 0,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    note TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (target_type, target_id)
                )
                """
            )
            existing_cols = {r[1] for r in con.execute("PRAGMA table_info(inspector_notes)").fetchall()}
            migrations = [
                ("author_override", "TEXT NOT NULL DEFAULT ''"),
                ("sft_status", "TEXT NOT NULL DEFAULT ''"),
                ("eval_status", "TEXT NOT NULL DEFAULT ''"),
                ("rule_bug", "INTEGER NOT NULL DEFAULT 0"),
            ]
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    con.execute(f"ALTER TABLE inspector_notes ADD COLUMN {col_name} {col_def}")
            con.commit()

    def _row_to_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "targetType": r["target_type"],
            "targetId": r["target_id"],
            "verdict": r["verdict"] or "",
            "authorOverride": r["author_override"] or "",
            "sftStatus": r["sft_status"] or "",
            "evalStatus": r["eval_status"] or "",
            "ruleBug": bool(r["rule_bug"]),
            "tags": _json_maybe(r["tags_json"]) or [],
            "note": r["note"] or "",
            "updatedAt": r["updated_at"],
        }

    def get_one(self, target_type: str, target_id: str) -> dict[str, Any] | None:
        with self._lock, contextlib.closing(self._connect()) as con:
            row = con.execute(
                """
                SELECT target_type, target_id, verdict, author_override, sft_status, eval_status,
                       rule_bug, tags_json, note, updated_at
                FROM inspector_notes
                WHERE target_type = ? AND target_id = ?
                """,
                (target_type, target_id),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def get_all(self) -> dict[tuple[str, str], dict[str, Any]]:
        with self._lock, contextlib.closing(self._connect()) as con:
            rows = con.execute(
                """
                SELECT target_type, target_id, verdict, author_override, sft_status, eval_status,
                       rule_bug, tags_json, note, updated_at
                FROM inspector_notes
                """
            ).fetchall()
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            out[(r["target_type"], r["target_id"])] = self._row_to_dict(r)
        return out

    def upsert(
        self,
        target_type: str,
        target_id: str,
        verdict: str | None = None,
        tags: list[str] | None = None,
        note: str | None = None,
        author_override: str | None = None,
        sft_status: str | None = None,
        eval_status: str | None = None,
        rule_bug: bool | None = None,
        merge: bool = False,
    ) -> dict[str, Any]:
        if target_type not in ("session", "event"):
            raise ValueError("targetType must be 'session' or 'event'")
        if not target_id:
            raise ValueError("targetId is required")

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock, contextlib.closing(self._connect()) as con:
            existing = None
            if merge:
                row = con.execute(
                    """
                    SELECT target_type, target_id, verdict, author_override, sft_status, eval_status,
                           rule_bug, tags_json, note, updated_at
                    FROM inspector_notes
                    WHERE target_type = ? AND target_id = ?
                    """,
                    (target_type, target_id),
                ).fetchone()
                if row:
                    existing = self._row_to_dict(row)

            def pick(val: Any, key: str, default: Any) -> Any:
                if val is not None:
                    return val
                if existing is not None:
                    return existing[key]
                return default

            clean_verdict = str(pick(verdict, "verdict", "") or "").strip()
            clean_author = str(pick(author_override, "authorOverride", "") or "").strip()
            clean_sft = str(pick(sft_status, "sftStatus", "") or "").strip()
            clean_eval = str(pick(eval_status, "evalStatus", "") or "").strip()
            clean_rule_bug = bool(pick(rule_bug, "ruleBug", False))
            raw_tags = pick(tags, "tags", []) or []
            clean_tags = sorted({str(t).strip() for t in raw_tags if t and str(t).strip()})
            clean_note = str(pick(note, "note", "") or "").strip()

            if clean_author not in self.VALID_AUTHORS:
                raise ValueError(f"Invalid authorOverride: {clean_author}")
            if clean_sft not in self.VALID_CURATION:
                raise ValueError(f"Invalid sftStatus: {clean_sft}")
            if clean_eval not in self.VALID_CURATION:
                raise ValueError(f"Invalid evalStatus: {clean_eval}")

            is_empty = (
                not clean_verdict
                and not clean_author
                and not clean_sft
                and not clean_eval
                and not clean_rule_bug
                and not clean_tags
                and not clean_note
            )
            if is_empty:
                con.execute(
                    "DELETE FROM inspector_notes WHERE target_type=? AND target_id=?",
                    (target_type, target_id),
                )
                con.commit()
                return {
                    "targetType": target_type,
                    "targetId": target_id,
                    "verdict": "",
                    "authorOverride": "",
                    "sftStatus": "",
                    "evalStatus": "",
                    "ruleBug": False,
                    "tags": [],
                    "note": "",
                    "updatedAt": now,
                    "deleted": True,
                }
            con.execute(
                """
                INSERT INTO inspector_notes (
                    target_type, target_id, verdict, author_override, sft_status, eval_status,
                    rule_bug, tags_json, note, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_type, target_id) DO UPDATE SET
                    verdict=excluded.verdict,
                    author_override=excluded.author_override,
                    sft_status=excluded.sft_status,
                    eval_status=excluded.eval_status,
                    rule_bug=excluded.rule_bug,
                    tags_json=excluded.tags_json,
                    note=excluded.note,
                    updated_at=excluded.updated_at
                """,
                (
                    target_type,
                    target_id,
                    clean_verdict,
                    clean_author,
                    clean_sft,
                    clean_eval,
                    1 if clean_rule_bug else 0,
                    json.dumps(clean_tags),
                    clean_note,
                    now,
                ),
            )
            con.commit()
        return {
            "targetType": target_type,
            "targetId": target_id,
            "verdict": clean_verdict,
            "authorOverride": clean_author,
            "sftStatus": clean_sft,
            "evalStatus": clean_eval,
            "ruleBug": clean_rule_bug,
            "tags": clean_tags,
            "note": clean_note,
            "updatedAt": now,
        }

    def batch_upsert(
        self,
        target_type: str,
        target_ids: list[str],
        verdict: str | None = None,
        tags: list[str] | None = None,
        note: str | None = None,
        author_override: str | None = None,
        sft_status: str | None = None,
        eval_status: str | None = None,
        rule_bug: bool | None = None,
        merge: bool = True,
        clear: bool = False,
    ) -> dict[str, Any]:
        if target_type not in ("session", "event"):
            raise ValueError("targetType must be 'session' or 'event'")
        unique_ids: list[str] = []
        seen_ids: set[str] = set()
        for raw in target_ids:
            tid = str(raw or "").strip()
            if tid and tid not in seen_ids:
                seen_ids.add(tid)
                unique_ids.append(tid)
        if not unique_ids:
            raise ValueError("At least one targetId is required")
        if len(unique_ids) > 10_000:
            raise ValueError("Batch limit is 10,000 items per operation")

        if author_override is not None and str(author_override).strip() not in self.VALID_AUTHORS:
            raise ValueError(f"Invalid authorOverride: {author_override}")
        if sft_status is not None and str(sft_status).strip() not in self.VALID_CURATION:
            raise ValueError(f"Invalid sftStatus: {sft_status}")
        if eval_status is not None and str(eval_status).strip() not in self.VALID_CURATION:
            raise ValueError(f"Invalid evalStatus: {eval_status}")

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        previous_states: dict[str, dict[str, Any] | None] = {tid: None for tid in unique_ids}
        notes_by_id: dict[str, dict[str, Any] | None] = {}

        with self._lock, contextlib.closing(self._connect()) as con:
            # Snapshot prior states in chunks so Undo restores exact previous DB state
            chunk_size = 450
            for start in range(0, len(unique_ids), chunk_size):
                chunk = unique_ids[start : start + chunk_size]
                placeholders = ",".join(["?"] * len(chunk))
                rows = con.execute(
                    f"""
                    SELECT target_type, target_id, verdict, author_override, sft_status, eval_status,
                           rule_bug, tags_json, note, updated_at
                    FROM inspector_notes
                    WHERE target_type = ? AND target_id IN ({placeholders})
                    """,
                    [target_type, *chunk],
                ).fetchall()
                for row in rows:
                    rec = self._row_to_dict(row)
                    previous_states[rec["targetId"]] = rec

            for tid in unique_ids:
                if clear:
                    con.execute(
                        "DELETE FROM inspector_notes WHERE target_type=? AND target_id=?",
                        (target_type, tid),
                    )
                    notes_by_id[tid] = None
                    continue

                existing = previous_states.get(tid) if merge else None

                def pick(val: Any, key: str, default: Any) -> Any:
                    if val is not None:
                        return val
                    if existing is not None:
                        return existing[key]
                    return default

                clean_verdict = str(pick(verdict, "verdict", "") or "").strip()
                clean_author = str(pick(author_override, "authorOverride", "") or "").strip()
                clean_sft = str(pick(sft_status, "sftStatus", "") or "").strip()
                clean_eval = str(pick(eval_status, "evalStatus", "") or "").strip()
                clean_rule_bug = bool(pick(rule_bug, "ruleBug", False))
                raw_tags = pick(tags, "tags", []) or []
                clean_tags = sorted({str(t).strip() for t in raw_tags if t and str(t).strip()})
                clean_note = str(pick(note, "note", "") or "").strip()

                is_empty = (
                    not clean_verdict
                    and not clean_author
                    and not clean_sft
                    and not clean_eval
                    and not clean_rule_bug
                    and not clean_tags
                    and not clean_note
                )
                if is_empty:
                    con.execute(
                        "DELETE FROM inspector_notes WHERE target_type=? AND target_id=?",
                        (target_type, tid),
                    )
                    notes_by_id[tid] = None
                    continue

                con.execute(
                    """
                    INSERT INTO inspector_notes (
                        target_type, target_id, verdict, author_override, sft_status, eval_status,
                        rule_bug, tags_json, note, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(target_type, target_id) DO UPDATE SET
                        verdict=excluded.verdict,
                        author_override=excluded.author_override,
                        sft_status=excluded.sft_status,
                        eval_status=excluded.eval_status,
                        rule_bug=excluded.rule_bug,
                        tags_json=excluded.tags_json,
                        note=excluded.note,
                        updated_at=excluded.updated_at
                    """,
                    (
                        target_type,
                        tid,
                        clean_verdict,
                        clean_author,
                        clean_sft,
                        clean_eval,
                        1 if clean_rule_bug else 0,
                        json.dumps(clean_tags),
                        clean_note,
                        now,
                    ),
                )
                notes_by_id[tid] = {
                    "targetType": target_type,
                    "targetId": tid,
                    "verdict": clean_verdict,
                    "authorOverride": clean_author,
                    "sftStatus": clean_sft,
                    "evalStatus": clean_eval,
                    "ruleBug": clean_rule_bug,
                    "tags": clean_tags,
                    "note": clean_note,
                    "updatedAt": now,
                }
            con.commit()

        return {
            "updatedCount": len(unique_ids),
            "affectedIds": unique_ids,
            "notesById": notes_by_id,
            "previousStates": previous_states,
        }

    def batch_restore(
        self,
        target_type: str,
        previous_states: dict[str, dict[str, Any] | None],
    ) -> dict[str, Any]:
        if target_type not in ("session", "event"):
            raise ValueError("targetType must be 'session' or 'event'")
        if not isinstance(previous_states, dict) or not previous_states:
            raise ValueError("previousStates must be a non-empty object")
        if len(previous_states) > 10_000:
            raise ValueError("Restore limit is 10,000 items per operation")

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        restored_notes: dict[str, dict[str, Any] | None] = {}

        with self._lock, contextlib.closing(self._connect()) as con:
            for raw_id, prev in previous_states.items():
                tid = str(raw_id or "").strip()
                if not tid:
                    continue
                if prev is None:
                    con.execute(
                        "DELETE FROM inspector_notes WHERE target_type=? AND target_id=?",
                        (target_type, tid),
                    )
                    restored_notes[tid] = None
                    continue

                clean_verdict = str(prev.get("verdict") or "").strip()
                clean_author = str(prev.get("authorOverride") or "").strip()
                clean_sft = str(prev.get("sftStatus") or "").strip()
                clean_eval = str(prev.get("evalStatus") or "").strip()
                clean_rule_bug = bool(prev.get("ruleBug", False))
                raw_tags = prev.get("tags") or []
                clean_tags = sorted({str(t).strip() for t in raw_tags if t and str(t).strip()})
                clean_note = str(prev.get("note") or "").strip()
                updated_at = str(prev.get("updatedAt") or now)

                if clean_author not in self.VALID_AUTHORS:
                    raise ValueError(f"Invalid authorOverride: {clean_author}")
                if clean_sft not in self.VALID_CURATION:
                    raise ValueError(f"Invalid sftStatus: {clean_sft}")
                if clean_eval not in self.VALID_CURATION:
                    raise ValueError(f"Invalid evalStatus: {clean_eval}")

                con.execute(
                    """
                    INSERT INTO inspector_notes (
                        target_type, target_id, verdict, author_override, sft_status, eval_status,
                        rule_bug, tags_json, note, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(target_type, target_id) DO UPDATE SET
                        verdict=excluded.verdict,
                        author_override=excluded.author_override,
                        sft_status=excluded.sft_status,
                        eval_status=excluded.eval_status,
                        rule_bug=excluded.rule_bug,
                        tags_json=excluded.tags_json,
                        note=excluded.note,
                        updated_at=excluded.updated_at
                    """,
                    (
                        target_type,
                        tid,
                        clean_verdict,
                        clean_author,
                        clean_sft,
                        clean_eval,
                        1 if clean_rule_bug else 0,
                        json.dumps(clean_tags),
                        clean_note,
                        updated_at,
                    ),
                )
                restored_notes[tid] = {
                    "targetType": target_type,
                    "targetId": tid,
                    "verdict": clean_verdict,
                    "authorOverride": clean_author,
                    "sftStatus": clean_sft,
                    "evalStatus": clean_eval,
                    "ruleBug": clean_rule_bug,
                    "tags": clean_tags,
                    "note": clean_note,
                    "updatedAt": updated_at,
                }
            con.commit()

        return {
            "restoredCount": len(restored_notes),
            "restoredNotes": restored_notes,
        }


class CorpusEngine:
    """Thread-safe read-only DuckDB query engine with in-memory label & benchmark overlays."""

    def __init__(
        self,
        db_path: Path,
        labels_dir: Path,
        benchmark_dir: Path,
        notes_db: Path,
    ) -> None:
        self.db_path = db_path
        self.labels_dir = labels_dir
        self.benchmark_dir = benchmark_dir
        self.notes = NotesStore(notes_db)

        self._ro_con: duckdb.DuckDBPyConnection | None = None
        self._con_lock = threading.Lock()
        self.warehouse_ready = False
        self._has_fts = False
        self._local = threading.local()

        # In-memory overlays loaded once at startup
        self.labels_by_event: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.label_sets: Counter[str] = Counter()
        self.benchmark_by_id: dict[str, dict[str, Any]] = {}
        self.benchmark_by_session: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
        self.eval_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._meta_cache: dict[str, Any] | None = None
        self._meta_lock = threading.Lock()
        # Histogram cache: base rows plus one payload per (bucket, kind), valid for one
        # database file signature (mtime and size).
        self._histogram_lock = threading.Lock()
        self._histogram_signature: tuple[int, int] | None = None
        self._histogram_rows: dict[str, list[tuple[Any, ...]]] = {}
        self._histogram_cache: dict[tuple[str, str, str | None], dict[str, Any]] = {}

        self.try_attach_warehouse()
        self._load_overlays()

    def try_attach_warehouse(self) -> bool:
        """Attach corpus.duckdb read-only if it now exists on disk (supports fresh-install refresh without restart)."""
        if self.warehouse_ready and self._ro_con is not None:
            return True
        if not self.db_path.exists():
            return False
        with self._con_lock:
            if self.warehouse_ready and self._ro_con is not None:
                return True
            if not self.db_path.exists():
                return False
            con: duckdb.DuckDBPyConnection | None = None
            try:
                con = duckdb.connect(str(self.db_path), read_only=True)
                required_tables = {"events", "sessions", "human_messages", "human_decisions", "secret_flags"}
                present_tables = {
                    row[0]
                    for row in con.execute(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_name IN ('events', 'sessions', 'human_messages', 'human_decisions', 'secret_flags')"
                    ).fetchall()
                }
                if required_tables.issubset(present_tables):
                    has_fts = bool(
                        con.execute(
                            "SELECT count(*) FROM information_schema.schemata "
                            "WHERE schema_name = 'fts_main_human_messages'"
                        ).fetchone()[0]
                    )
                    self._ro_con = con
                    self._has_fts = has_fts
                    self.warehouse_ready = True
                    self._local = threading.local()
                    with self._meta_lock:
                        self._meta_cache = None
                    with self._histogram_lock:
                        self._histogram_signature = None
                        self._histogram_rows.clear()
                        self._histogram_cache.clear()
                    return True
                con.close()
                con = None
            except Exception:
                if con is not None:
                    try:
                        con.close()
                    except Exception:
                        pass
                return False
        return False

    def cursor(self) -> duckdb.DuckDBPyConnection:
        if self._ro_con is None:
            self.try_attach_warehouse()
        if self._ro_con is None:
            raise RuntimeError("Warehouse database is not initialized yet")
        cur = getattr(self._local, "cur", None)
        if cur is None:
            cur = self._ro_con.cursor()
            self._local.cur = cur
        return cur

    def _load_overlays(self) -> None:
        # 1. External human/agent labels under warehouse/labels (skip superseded/)
        if self.labels_dir.exists():
            for child in sorted(self.labels_dir.iterdir()):
                if not child.is_dir() or child.name == "superseded":
                    continue
                dataset = child.name
                for jf in sorted(child.glob("*.jsonl")):
                    if jf.name == "rows.jsonl":
                        continue
                    source = jf.stem
                    try:
                        with jf.open("r", encoding="utf-8", errors="replace") as fh:
                            for line in fh:
                                line = line.strip()
                                if not line:
                                    continue
                                try:
                                    obj = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                if not isinstance(obj, dict):
                                    continue
                                eid = obj.get("event_id")
                                if not eid:
                                    continue
                                entry = {
                                    "dataset": dataset,
                                    "source": source,
                                    "labeler": obj.get("labeler") or ("answerKey" if source == "answerKey" else source),
                                    "label": obj.get("label") or obj.get("verdict") or "",
                                    "verdict": obj.get("verdict") or "",
                                    "group": obj.get("group") or "",
                                    "does": obj.get("does") or "",
                                    "why": obj.get("why") or "",
                                    "rule": obj.get("rule") or "",
                                    "signal": obj.get("signal") or "",
                                    "at": obj.get("at") or "",
                                }
                                self.labels_by_event[eid].append(entry)
                                self.label_sets[dataset] += 1
                    except OSError:
                        continue

        # 2. benchmarkV1 provenance index
        prov_path = self.benchmark_dir / "provenanceIndex.jsonl"
        if prov_path.exists():
            try:
                with prov_path.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        hid = obj.get("id")
                        if not hid:
                            continue
                        prov = obj.get("provenance") or {}
                        if not isinstance(prov, dict):
                            prov = {}
                        rec = {
                            "split": obj.get("split") or "",
                            "taskGroupId": obj.get("taskGroupId") or "",
                            "dataClass": obj.get("dataClass") or "",
                            "reviser": prov.get("reviser") or "",
                            "product": obj.get("product") or "",
                            "sessionId": obj.get("sessionId") or "",
                        }
                        self.benchmark_by_id[hid] = rec
                        if rec["product"] and rec["sessionId"] and rec["split"]:
                            self.benchmark_by_session[(rec["product"], rec["sessionId"])][rec["split"]] += 1
            except OSError:
                pass

        # 3. Latest benchmark eval runs (lightweight index by human_id)
        runs_dir = self.benchmark_dir / "eval" / "runs"
        if runs_dir.exists():
            for rf in sorted(runs_dir.glob("*.json"))[-8:]:
                try:
                    data = json.loads(rf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                summary = data.get("summary") or {}
                model_label = str(summary.get("model") or rf.stem)
                if "/" in model_label:
                    model_label = model_label.rsplit("/", 1)[-1]
                for row in data.get("rows") or []:
                    rid = row.get("id")
                    if not rid:
                        continue
                    self.eval_by_id[rid].append(
                        {
                            "runFile": rf.name,
                            "backend": summary.get("backend"),
                            "model": model_label,
                            "retrieval": summary.get("retrieval"),
                            "scores": row.get("scores"),
                            "outputPreview": row.get("outputPreview", "")[:240],
                        }
                    )

    def _notes_snapshot(self) -> dict[tuple[str, str], dict[str, Any]]:
        return self.notes.get_all()

    def _matching_note_ids(
        self,
        target_type: str,
        has_notes: str,
        note_tag: str,
        note_verdict: str,
        author_override: str = "",
        sft_status: str = "",
        eval_status: str = "",
        rule_bug: str = "",
    ) -> set[str] | None:
        if (
            not has_notes
            and not note_tag
            and not note_verdict
            and not author_override
            and not sft_status
            and not eval_status
            and not rule_bug
        ):
            return None
        all_notes = self._notes_snapshot()
        matched: set[str] = set()
        for (tt, tid), rec in all_notes.items():
            if tt != target_type:
                continue
            if note_tag and note_tag not in rec.get("tags", []):
                continue
            if note_verdict and rec.get("verdict") != note_verdict:
                continue
            if author_override:
                ao = rec.get("authorOverride") or ""
                if author_override == "any":
                    if not ao:
                        continue
                elif ao != author_override:
                    continue
            if sft_status and rec.get("sftStatus") != sft_status:
                continue
            if eval_status and rec.get("evalStatus") != eval_status:
                continue
            if rule_bug == "true" and not rec.get("ruleBug"):
                continue
            matched.add(tid)
        return matched

    def get_meta(self, refresh: bool = False) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not self.warehouse_ready:
            self.try_attach_warehouse()
        if not self.warehouse_ready:
            return {
                "warehouseReady": False,
                "dbPath": self.db_path.name,
                "dbBytes": 0,
                "counts": {
                    "events": 0,
                    "sessions": 0,
                    "humanMessages": 0,
                    "canonicalMessages": 0,
                    "canonicalDarrell": 0,
                    "humanDecisions": 0,
                    "secretFlags": 0,
                    "secretEvents": 0,
                    "assistantMessages": 0,
                    "userMessages": 0,
                    "labeledEvents": len(self.labels_by_event),
                    "benchmarkRows": len(self.benchmark_by_id),
                },
                "dateRange": {"minUtc": None, "maxUtc": None},
                "facets": {
                    "products": [],
                    "snapshots": [],
                    "hosts": [],
                    "clients": [],
                    "roles": [],
                    "kinds": [],
                    "authors": [],
                    "signals": [],
                    "modalities": [],
                    "vias": [],
                    "rules": [],
                    "secretKinds": [],
                    "piiKinds": [],
                    "models": [],
                    "tools": [],
                    "labelSets": [],
                    "benchmarkSplits": [],
                    "dataClasses": [],
                },
                "notesSummary": self._notes_summary(),
                "queryMs": round((time.perf_counter() - t0) * 1000, 1),
            }
        with self._meta_lock:
            if self._meta_cache is not None and not refresh:
                res = dict(self._meta_cache)
                res["notesSummary"] = self._notes_summary()
                res["queryMs"] = round((time.perf_counter() - t0) * 1000, 1)
                return res

        cur = self.cursor()
        counts = cur.execute(
            """
            SELECT
                (SELECT count(*) FROM events) AS events,
                (SELECT count(*) FROM sessions) AS sessions,
                (SELECT count(*) FROM human_messages) AS human_messages,
                (SELECT count(*) FROM human_messages WHERE is_canonical) AS canonical_messages,
                (SELECT count(*) FROM human_messages WHERE author = 'darrell' AND is_canonical) AS canonical_darrell,
                (SELECT count(*) FROM human_decisions) AS human_decisions,
                (SELECT count(*) FROM secret_flags) AS secret_flags,
                (SELECT min(ts_utc) FROM events WHERE ts_utc IS NOT NULL) AS min_ts,
                (SELECT max(ts_utc) FROM events WHERE ts_utc IS NOT NULL) AS max_ts,
                (SELECT count(DISTINCT event_id) FROM secret_flags) AS secret_events,
                (SELECT count(*) FROM events WHERE role = 'assistant' AND kind = 'message') AS assistant_messages,
                (SELECT count(*) FROM events WHERE role = 'user' AND kind = 'message') AS user_messages
            """
        ).fetchone()

        def facet_list(sql: str) -> list[dict[str, Any]]:
            return [{"value": r[0], "count": int(r[1])} for r in cur.execute(sql).fetchall() if r[0] is not None and r[0] != ""]

        products = [
            {"value": r[0], "sessions": int(r[1]), "events": int(r[2]), "darrellPrompts": int(r[3])}
            for r in cur.execute(
                "SELECT product, count(*), sum(events), sum(darrell_prompts) FROM sessions GROUP BY 1 ORDER BY 3 DESC"
            ).fetchall()
        ]
        snapshots = facet_list(
            f"SELECT {_sql_snapshot_expr('lake_path')} AS snap, count(*) FROM sessions WHERE lake_path IS NOT NULL GROUP BY 1 ORDER BY 1 DESC"
        )
        hosts = facet_list("SELECT host, count(*) FROM sessions GROUP BY 1 ORDER BY 2 DESC")
        clients = facet_list("SELECT client, count(*) FROM sessions GROUP BY 1 ORDER BY 2 DESC LIMIT 30")
        roles = facet_list("SELECT role, count(*) FROM events GROUP BY 1 ORDER BY 2 DESC")
        kinds = facet_list("SELECT kind, count(*) FROM events GROUP BY 1 ORDER BY 2 DESC")
        authors = facet_list("SELECT author, count(*) FROM human_decisions GROUP BY 1 ORDER BY 2 DESC")
        signals = facet_list("SELECT signal, count(*) FROM human_decisions GROUP BY 1 ORDER BY 2 DESC")
        modalities = facet_list("SELECT modality, count(*) FROM human_decisions GROUP BY 1 ORDER BY 2 DESC")
        vias = facet_list("SELECT via, count(*) FROM human_decisions GROUP BY 1 ORDER BY 2 DESC")
        rules = facet_list("SELECT rule, count(*) FROM human_decisions GROUP BY 1 ORDER BY 2 DESC LIMIT 60")
        secret_kinds = facet_list("SELECT secret_kind, count(*) FROM secret_flags GROUP BY 1 ORDER BY 2 DESC")
        pii_kinds = facet_list(
            "SELECT k, count(*) FROM human_messages, UNNEST(pii_kinds) t(k) GROUP BY 1 ORDER BY 2 DESC"
        )
        models = facet_list(
            "SELECT model, count(*) FROM events WHERE model IS NOT NULL AND model != '' GROUP BY 1 ORDER BY 2 DESC LIMIT 50"
        )
        tools = facet_list(
            "SELECT json_extract_string(source_flags, '$.tool') AS t, count(*) FROM events WHERE source_flags IS NOT NULL AND json_extract_string(source_flags, '$.tool') IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 40"
        )

        bench_splits = Counter(v["split"] for v in self.benchmark_by_id.values() if v.get("split"))
        bench_classes = Counter(v["dataClass"] for v in self.benchmark_by_id.values() if v.get("dataClass"))

        meta = {
            "warehouseReady": True,
            "dbPath": str(self.db_path),
            "dbBytes": self.db_path.stat().st_size,
            "counts": {
                "events": int(counts[0]),
                "sessions": int(counts[1]),
                "humanMessages": int(counts[2]),
                "canonicalMessages": int(counts[3]),
                "canonicalDarrell": int(counts[4]),
                "humanDecisions": int(counts[5]),
                "secretFlags": int(counts[6]),
                "secretEvents": int(counts[9]),
                "assistantMessages": int(counts[10]),
                "userMessages": int(counts[11]),
                "labeledEvents": len(self.labels_by_event),
                "benchmarkRows": len(self.benchmark_by_id),
            },
            "dateRange": {"minUtc": _iso(counts[7]), "maxUtc": _iso(counts[8])},
            "facets": {
                "products": products,
                "snapshots": snapshots,
                "hosts": hosts,
                "clients": clients,
                "roles": roles,
                "kinds": kinds,
                "authors": authors,
                "signals": signals,
                "modalities": modalities,
                "vias": vias,
                "rules": rules,
                "secretKinds": secret_kinds,
                "piiKinds": pii_kinds,
                "models": models,
                "tools": tools,
                "labelSets": [{"value": k, "count": v} for k, v in self.label_sets.most_common()],
                "benchmarkSplits": [{"value": k, "count": v} for k, v in bench_splits.most_common()],
                "dataClasses": [{"value": k, "count": v} for k, v in bench_classes.most_common()],
            },
        }
        with self._meta_lock:
            self._meta_cache = meta
        if refresh:
            # A forced meta refresh also drops the histogram cache so both stay in step.
            with self._histogram_lock:
                self._histogram_signature = None
                self._histogram_rows.clear()
                self._histogram_cache.clear()
        out = dict(meta)
        out["notesSummary"] = self._notes_summary()
        out["queryMs"] = round((time.perf_counter() - t0) * 1000, 1)
        return out

    def _notes_summary(self) -> dict[str, Any]:
        all_notes = self._notes_snapshot()
        tags = Counter()
        verdicts = Counter()
        author_overrides = Counter()
        sft_statuses = Counter()
        eval_statuses = Counter()
        by_type = Counter()
        rule_bugs = 0
        for (tt, _), rec in all_notes.items():
            by_type[tt] += 1
            if rec.get("verdict"):
                verdicts[rec["verdict"]] += 1
            if rec.get("authorOverride"):
                author_overrides[rec["authorOverride"]] += 1
            if rec.get("sftStatus"):
                sft_statuses[rec["sftStatus"]] += 1
            if rec.get("evalStatus"):
                eval_statuses[rec["evalStatus"]] += 1
            if rec.get("ruleBug"):
                rule_bugs += 1
            for tg in rec.get("tags", []):
                tags[tg] += 1
        return {
            "total": len(all_notes),
            "sessions": by_type["session"],
            "events": by_type["event"],
            "authorOverrides": [{"value": k, "count": v} for k, v in author_overrides.most_common()],
            "authorOverridesTotal": sum(author_overrides.values()),
            "sftStatuses": [{"value": k, "count": v} for k, v in sft_statuses.most_common()],
            "evalStatuses": [{"value": k, "count": v} for k, v in eval_statuses.most_common()],
            "ruleBugs": rule_bugs,
            "verdicts": [{"value": k, "count": v} for k, v in verdicts.most_common()],
            "tags": [{"value": k, "count": v} for k, v in tags.most_common()],
        }

    def query_sessions(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not self.warehouse_ready:
            self.try_attach_warehouse()
        if not self.warehouse_ready:
            return {"total": 0, "items": [], "warehouseReady": False, "queryMs": round((time.perf_counter() - t0) * 1000, 1)}
        cur = self.cursor()
        where: list[str] = ["1=1"]
        params: list[Any] = []

        q = _first_param(qs, "q")
        if q:
            where.append(
                "(lower(coalesce(s.title,'')) LIKE ? OR lower(s.session_id) LIKE ? OR lower(coalesce(s.cwd,'')) LIKE ? OR lower(array_to_string(coalesce(s.models, []), ' ')) LIKE ?"
                " OR (s.product, s.session_id) IN (SELECT (e.product, e.session_id) FROM events e WHERE contains(lower(coalesce(e.text,'')), ?)))"
            )
            pat = f"%{q.lower()}%"
            params.extend([pat, pat, pat, pat, q.lower()])

        products = _multi_param(qs, "product")
        if products:
            where.append(f"s.product IN ({','.join(['?'] * len(products))})")
            params.extend(products)

        hosts = _multi_param(qs, "host")
        if hosts:
            where.append(f"s.host IN ({','.join(['?'] * len(hosts))})")
            params.extend(hosts)

        clients = _multi_param(qs, "client")
        if clients:
            where.append(f"s.client IN ({','.join(['?'] * len(clients))})")
            params.extend(clients)

        snapshots = _multi_param(qs, "snapshot")
        if snapshots:
            where.append(f"{_sql_snapshot_expr('s.lake_path')} IN ({','.join(['?'] * len(snapshots))})")
            params.extend(snapshots)

        model = _first_param(qs, "model")
        if model:
            where.append("list_contains(coalesce(s.models, []), ?)")
            params.append(model)

        is_sub = _first_param(qs, "isSubagent", "all")
        if is_sub == "only":
            where.append("s.is_subagent = true")
        elif is_sub == "exclude":
            where.append("coalesce(s.is_subagent, false) = false")

        tree_mode = _first_param(qs, "tree", "all")
        if tree_mode == "roots":
            where.append("s.parent_session_id IS NULL")
        elif tree_mode == "children":
            where.append("s.parent_session_id IS NOT NULL")
        elif tree_mode == "hasChildren":
            where.append(
                "EXISTS (SELECT 1 FROM sessions c WHERE c.product = s.product AND c.parent_session_id = s.session_id)"
            )

        date_from = _first_param(qs, "dateFrom")
        date_to = _first_param(qs, "dateTo")
        _append_utc_date_bounds("s.last_ts", "s.first_ts", date_from, date_to, where, params)

        min_ev = _opt_int(qs, "minEvents")
        if min_ev is not None:
            where.append("s.events >= ?")
            params.append(min_ev)
        max_ev = _opt_int(qs, "maxEvents")
        if max_ev is not None:
            where.append("s.events <= ?")
            params.append(max_ev)
        min_pr = _opt_int(qs, "minPrompts")
        if min_pr is not None:
            where.append("s.darrell_prompts >= ?")
            params.append(min_pr)

        has_secrets = _first_param(qs, "hasSecrets")
        if has_secrets == "true":
            where.append(
                "EXISTS (SELECT 1 FROM secret_flags sf JOIN events e USING (event_id) WHERE e.product = s.product AND e.session_id = s.session_id)"
            )

        note_ids = self._matching_note_ids(
            "session",
            _first_param(qs, "hasNotes"),
            _first_param(qs, "noteTag"),
            _first_param(qs, "noteVerdict"),
        )
        if note_ids is not None:
            if not note_ids:
                return {"total": 0, "items": [], "queryMs": round((time.perf_counter() - t0) * 1000, 1)}
            where.append(f"(s.product || ':' || s.session_id) IN ({','.join(['?'] * len(note_ids))})")
            params.extend(sorted(note_ids))

        sort_map = {
            "last_ts_desc": "s.last_ts DESC NULLS LAST, s.events DESC",
            "last_ts_asc": "s.last_ts ASC NULLS LAST, s.events DESC",
            "first_ts_desc": "s.first_ts DESC NULLS LAST",
            "events_desc": "s.events DESC, s.last_ts DESC NULLS LAST",
            "prompts_desc": "s.darrell_prompts DESC, s.last_ts DESC NULLS LAST",
        }
        order_by = sort_map.get(_first_param(qs, "sort", "last_ts_desc"), sort_map["last_ts_desc"])
        limit = _int_param(qs, "limit", 50, 1, 200)
        offset = _int_param(qs, "offset", 0, 0, 1000000)

        where_sql = " AND ".join(where)
        total = int(cur.execute(f"SELECT count(*) FROM sessions s WHERE {where_sql}", params).fetchone()[0])

        rows = cur.execute(
            f"""
            SELECT s.product, s.session_id, s.title, s.account, s.host, s.client,
                   s.is_subagent, s.parent_session_id, s.cwd,
                   s.first_ts, s.last_ts, s.events, s.darrell_prompts, s.models, s.lake_path,
                   (SELECT count(*) FROM sessions c WHERE c.product = s.product AND c.parent_session_id = s.session_id) AS child_count
            FROM sessions s
            WHERE {where_sql}
            ORDER BY {order_by}
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()

        all_notes = self._notes_snapshot()
        items = []
        for r in rows:
            prod, sid = r[0], r[1]
            key = f"{prod}:{sid}"
            bcounts = self.benchmark_by_session.get((prod, sid))
            items.append(
                {
                    "key": key,
                    "product": prod,
                    "sessionId": sid,
                    "title": r[2] or "",
                    "account": r[3] or "",
                    "host": r[4] or "",
                    "client": r[5] or "",
                    "isSubagent": bool(r[6]),
                    "parentSessionId": r[7],
                    "cwd": r[8] or "",
                    "firstTs": _iso(r[9]),
                    "lastTs": _iso(r[10]),
                    "events": int(r[11] or 0),
                    "darrellPrompts": int(r[12] or 0),
                    "models": [m for m in (r[13] or []) if m],
                    "lakePath": r[14] or "",
                    "snapshot": _snapshot_from_lake(r[14]),
                    "childCount": int(r[15] or 0),
                    "benchmarkSplits": dict(bcounts) if bcounts else {},
                    "note": all_notes.get(("session", key)),
                }
            )

        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": items,
            "queryMs": round((time.perf_counter() - t0) * 1000, 1),
        }

    def query_messages(
        self,
        qs: dict[str, list[str]],
        _ids_only: bool = False,
        _ids_limit: int = 5000,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        scope = _first_param(qs, "scope", "human_messages")
        if not self.warehouse_ready:
            self.try_attach_warehouse()
        if not self.warehouse_ready:
            if _ids_only:
                return {"ids": [], "total": 0, "truncated": False}
            return {"scope": scope, "total": 0, "items": [], "warehouseReady": False, "queryMs": round((time.perf_counter() - t0) * 1000, 1)}
        cur = self.cursor()
        if scope == "all_decisions":
            return self._query_all_decisions(qs, t0, _ids_only=_ids_only, _ids_limit=_ids_limit)

        where: list[str] = ["1=1"]
        params: list[Any] = []

        q = _first_param(qs, "q")
        search_mode = _first_param(qs, "searchMode", "fts")
        use_fts = bool(q and search_mode == "fts" and self._has_fts)
        if q and not use_fts:
            where.append(
                "(contains(lower(coalesce(hm.text_typed,'')), ?) OR contains(lower(coalesce(hm.text_raw,'')), ?) OR contains(lower(coalesce(hm.reply_final_text,'')), ?) OR contains(lower(coalesce(hm.session_title,'')), ?))"
            )
            ql = q.lower()
            params.extend([ql, ql, ql, ql])

        products = _multi_param(qs, "product")
        if products:
            where.append(f"hm.product IN ({','.join(['?'] * len(products))})")
            params.extend(products)

        hosts = _multi_param(qs, "host")
        if hosts:
            where.append(f"hm.host IN ({','.join(['?'] * len(hosts))})")
            params.extend(hosts)

        clients = _multi_param(qs, "client")
        if clients:
            where.append(f"hm.client IN ({','.join(['?'] * len(clients))})")
            params.extend(clients)

        snapshots = _multi_param(qs, "snapshot")
        if snapshots:
            where.append(f"{_sql_snapshot_expr('hm.lake_path')} IN ({','.join(['?'] * len(snapshots))})")
            params.extend(snapshots)

        authors = _multi_param(qs, "author")
        if authors:
            where.append(f"hm.author IN ({','.join(['?'] * len(authors))})")
            params.extend(authors)

        signals = _multi_param(qs, "signal")
        if signals:
            where.append(f"hm.signal IN ({','.join(['?'] * len(signals))})")
            params.extend(signals)

        modalities = _multi_param(qs, "modality")
        if modalities:
            where.append(f"hm.modality IN ({','.join(['?'] * len(modalities))})")
            params.extend(modalities)

        vias = _multi_param(qs, "via")
        if vias:
            where.append(f"hm.via IN ({','.join(['?'] * len(vias))})")
            params.extend(vias)

        rules = _multi_param(qs, "rule")
        if rules:
            where.append(f"hm.rule IN ({','.join(['?'] * len(rules))})")
            params.extend(rules)

        model = _first_param(qs, "model")
        if model:
            where.append("(hm.model_after = ? OR hm.model_before = ?)")
            params.extend([model, model])

        is_canon = _first_param(qs, "isCanonical", "all")
        if is_canon == "true":
            where.append("hm.is_canonical = true")
        elif is_canon == "false":
            where.append("coalesce(hm.is_canonical, false) = false")

        on_main = _first_param(qs, "onMainPath", "all")
        if on_main == "true":
            where.append("hm.on_main_path = true")
        elif on_main == "false":
            where.append("coalesce(hm.on_main_path, false) = false")

        has_secret = _first_param(qs, "hasSecret", "all")
        if has_secret == "true":
            where.append("(hm.has_secret = true OR hm.context_has_secret = true)")
        elif has_secret == "direct":
            where.append("hm.has_secret = true")
        elif has_secret == "false":
            where.append("coalesce(hm.has_secret, false) = false AND coalesce(hm.context_has_secret, false) = false")

        pii_kinds = _multi_param(qs, "piiKind")
        if pii_kinds:
            or_parts = ["list_contains(coalesce(hm.pii_kinds, []), ?)" for _ in pii_kinds]
            where.append(f"({' OR '.join(or_parts)})")
            params.extend(pii_kinds)
        elif _first_param(qs, "hasPii") == "true":
            where.append("len(coalesce(hm.pii_kinds, [])) > 0")

        if _first_param(qs, "hasRemovedSpans") == "true":
            where.append("hm.removed_spans IS NOT NULL AND hm.removed_spans != '' AND hm.removed_spans != '[]'")
        if _first_param(qs, "hasPasted") == "true":
            where.append("hm.pasted_text IS NOT NULL AND hm.pasted_text != ''")
        if _first_param(qs, "hasAttachments") == "true":
            where.append("hm.attachments IS NOT NULL AND hm.attachments != '' AND hm.attachments != '[]'")

        date_from = _first_param(qs, "dateFrom")
        date_to = _first_param(qs, "dateTo")
        _append_utc_date_bounds("hm.ts_utc", "hm.ts_utc", date_from, date_to, where, params)

        min_chars = _opt_int(qs, "minChars")
        if min_chars is not None:
            where.append("hm.chars >= ?")
            params.append(min_chars)
        max_chars = _opt_int(qs, "maxChars")
        if max_chars is not None:
            where.append("hm.chars <= ?")
            params.append(max_chars)

        # Overlay ID filters (labels, benchmark split/dataClass, personal notes)
        id_sets: list[set[str]] = []

        has_labels = _first_param(qs, "hasLabels")
        label_set = _first_param(qs, "labelSet")
        if has_labels == "true" or label_set:
            matched_lbl = {
                eid
                for eid, entries in self.labels_by_event.items()
                if not label_set or any(e["dataset"] == label_set for e in entries)
            }
            id_sets.append(matched_lbl)

        bench_splits = _multi_param(qs, "benchmarkSplit")
        data_classes = _multi_param(qs, "dataClass")
        if bench_splits or data_classes:
            if "none" in bench_splits and len(bench_splits) == 1 and not data_classes:
                # Special case: rows NOT in benchmarkV1
                if self.benchmark_by_id:
                    excluded = sorted(self.benchmark_by_id.keys())
                    where.append(f"hm.human_id NOT IN ({','.join(['?'] * len(excluded))})")
                    params.extend(excluded)
            else:
                matched_b = {
                    hid
                    for hid, rec in self.benchmark_by_id.items()
                    if (not bench_splits or rec["split"] in bench_splits)
                    and (not data_classes or rec["dataClass"] in data_classes)
                }
                id_sets.append(matched_b)

        note_ids = self._matching_note_ids(
            "event",
            _first_param(qs, "hasNotes"),
            _first_param(qs, "noteTag"),
            _first_param(qs, "noteVerdict"),
            _first_param(qs, "authorOverride"),
            _first_param(qs, "sftStatus"),
            _first_param(qs, "evalStatus"),
            _first_param(qs, "ruleBug"),
        )
        if note_ids is not None:
            id_sets.append(note_ids)

        if id_sets:
            intersected = set.intersection(*id_sets)
            if not intersected:
                if _ids_only:
                    return {"total": 0, "ids": [], "truncated": False}
                return {"total": 0, "items": [], "queryMs": round((time.perf_counter() - t0) * 1000, 1)}
            ids_sorted = sorted(intersected)
            where.append(f"hm.human_id IN ({','.join(['?'] * len(ids_sorted))})")
            params.extend(ids_sorted)

        limit = _int_param(qs, "limit", 50, 1, 200)
        offset = _int_param(qs, "offset", 0, 0, 500000)
        sort_key = _first_param(qs, "sort", "relevance" if use_fts else "ts_desc")

        where_sql = " AND ".join(where)
        if _ids_only:
            cap = max(1, min(int(_ids_limit), 10_000))
            if use_fts:
                order_sql = {
                    "relevance": "fts_score DESC, ts_utc DESC NULLS LAST",
                    "ts_desc": "ts_utc DESC NULLS LAST",
                    "ts_asc": "ts_utc ASC NULLS LAST",
                    "chars_desc": "chars DESC NULLS LAST",
                    "chars_asc": "chars ASC NULLS LAST",
                }.get(sort_key, "fts_score DESC")
                base_cte = f"""
                    WITH scored AS (
                        SELECT hm.human_id, hm.ts_utc, hm.chars,
                               fts_main_human_messages.match_bm25(hm.human_id, ?) AS fts_score
                        FROM human_messages hm
                        WHERE {where_sql}
                    )
                """
                full_params = [q] + params
                rows = cur.execute(
                    f"""
                    {base_cte}
                    SELECT human_id, count(*) OVER() AS total_matched
                    FROM scored
                    WHERE fts_score IS NOT NULL
                    ORDER BY {order_sql}
                    LIMIT ?
                    """,
                    full_params + [cap],
                ).fetchall()
                ids = [r[0] for r in rows]
                total = int(rows[0][1]) if rows else 0
            else:
                order_sql = {
                    "ts_desc": "hm.ts_utc DESC NULLS LAST, hm.seq DESC",
                    "ts_asc": "hm.ts_utc ASC NULLS LAST, hm.seq ASC",
                    "chars_desc": "hm.chars DESC NULLS LAST",
                    "chars_asc": "hm.chars ASC NULLS LAST",
                }.get(sort_key, "hm.ts_utc DESC NULLS LAST, hm.seq DESC")
                total = int(
                    cur.execute(f"SELECT count(*) FROM human_messages hm WHERE {where_sql}", params).fetchone()[0]
                )
                rows = cur.execute(
                    f"SELECT hm.human_id FROM human_messages hm WHERE {where_sql} ORDER BY {order_sql} LIMIT ?",
                    params + [cap],
                ).fetchall()
                ids = [r[0] for r in rows]
            return {"total": total, "ids": ids, "truncated": total > len(ids)}
        if use_fts:
            order_sql = {
                "relevance": "fts_score DESC, ts_utc DESC NULLS LAST",
                "ts_desc": "ts_utc DESC NULLS LAST",
                "ts_asc": "ts_utc ASC NULLS LAST",
                "chars_desc": "chars DESC NULLS LAST",
                "chars_asc": "chars ASC NULLS LAST",
            }.get(sort_key, "fts_score DESC")
            base_cte = f"""
                WITH scored AS (
                    SELECT hm.*, fts_main_human_messages.match_bm25(hm.human_id, ?) AS fts_score
                    FROM human_messages hm
                    WHERE {where_sql}
                )
            """
            full_params = [q] + params
            rows = cur.execute(
                f"""
                {base_cte}
                SELECT human_id, product, client, host, session_id, session_title, seq, ts_utc,
                       on_main_path, author, signal, modality, via, rule, copy_of,
                       left(coalesce(text_typed, ''), 500) AS text_typed_preview,
                       left(coalesce(text_raw, ''), 500) AS text_raw_preview,
                       length(coalesce(pasted_text, '')) AS pasted_len,
                       removed_spans, attachments,
                       model_before, model_after, tool_calls_after, assistant_messages_after,
                       left(coalesce(reply_final_text, ''), 320) AS reply_preview,
                       chars, is_canonical, has_secret, context_has_secret, pii_kinds, lake_path, turn_index,
                       fts_score,
                       count(*) OVER() AS total_matched
                FROM scored
                WHERE fts_score IS NOT NULL
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                full_params + [limit, offset],
            ).fetchall()
            if rows:
                total = int(rows[0][33])
            else:
                total = int(
                    cur.execute(
                        f"{base_cte} SELECT count(*) FROM scored WHERE fts_score IS NOT NULL",
                        full_params,
                    ).fetchone()[0]
                )
        else:
            order_sql = {
                "ts_desc": "hm.ts_utc DESC NULLS LAST, hm.seq DESC",
                "ts_asc": "hm.ts_utc ASC NULLS LAST, hm.seq ASC",
                "chars_desc": "hm.chars DESC NULLS LAST",
                "chars_asc": "hm.chars ASC NULLS LAST",
            }.get(sort_key, "hm.ts_utc DESC NULLS LAST, hm.seq DESC")
            total = int(
                cur.execute(f"SELECT count(*) FROM human_messages hm WHERE {where_sql}", params).fetchone()[0]
            )
            rows = cur.execute(
                f"""
                SELECT hm.human_id, hm.product, hm.client, hm.host, hm.session_id, hm.session_title, hm.seq, hm.ts_utc,
                       hm.on_main_path, hm.author, hm.signal, hm.modality, hm.via, hm.rule, hm.copy_of,
                       left(coalesce(hm.text_typed, ''), 500) AS text_typed_preview,
                       left(coalesce(hm.text_raw, ''), 500) AS text_raw_preview,
                       length(coalesce(hm.pasted_text, '')) AS pasted_len,
                       hm.removed_spans, hm.attachments,
                       hm.model_before, hm.model_after, hm.tool_calls_after, hm.assistant_messages_after,
                       left(coalesce(hm.reply_final_text, ''), 320) AS reply_preview,
                       hm.chars, hm.is_canonical, hm.has_secret, hm.context_has_secret, hm.pii_kinds, hm.lake_path, hm.turn_index,
                       NULL AS fts_score
                FROM human_messages hm
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            ).fetchall()

        all_notes = self._notes_snapshot()
        items = []
        for r in rows:
            hid = r[0]
            rem = _json_maybe(r[18])
            att = _json_maybe(r[19])
            items.append(
                {
                    "id": hid,
                    "product": r[1],
                    "client": r[2] or "",
                    "host": r[3] or "",
                    "sessionId": r[4],
                    "sessionTitle": r[5] or "",
                    "seq": int(r[6] or 0),
                    "tsUtc": _iso(r[7]),
                    "onMainPath": bool(r[8]),
                    "author": r[9] or "",
                    "signal": r[10] or "",
                    "modality": r[11] or "",
                    "via": r[12] or "",
                    "rule": r[13] or "",
                    "copyOf": r[14],
                    "textTyped": r[15] or "",
                    "textRaw": r[16] or "",
                    "pastedChars": int(r[17] or 0),
                    "removedSpansCount": len(rem) if isinstance(rem, list) else (1 if rem else 0),
                    "attachmentsCount": len(att) if isinstance(att, list) else (1 if att else 0),
                    "modelBefore": r[20] or "",
                    "modelAfter": r[21] or "",
                    "toolCallsAfter": int(r[22] or 0),
                    "modelMessagesAfter": int(r[23] or 0),
                    "replyPreview": r[24] or "",
                    "chars": int(r[25] or 0),
                    "isCanonical": bool(r[26]),
                    "hasSecret": bool(r[27]),
                    "contextHasSecret": bool(r[28]),
                    "piiKinds": list(r[29] or []),
                    "snapshot": _snapshot_from_lake(r[30]),
                    "turnIndex": int(r[31]) if r[31] is not None else None,
                    "ftsScore": round(float(r[32]), 3) if r[32] is not None else None,
                    "labels": self.labels_by_event.get(hid, []),
                    "benchmark": self.benchmark_by_id.get(hid),
                    "evalRuns": self.eval_by_id.get(hid, []),
                    "note": all_notes.get(("event", hid)),
                }
            )

        return {
            "scope": "human_messages",
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": items,
            "queryMs": round((time.perf_counter() - t0) * 1000, 1),
        }

    def _query_all_decisions(
        self,
        qs: dict[str, list[str]],
        t0: float,
        _ids_only: bool = False,
        _ids_limit: int = 5000,
    ) -> dict[str, Any]:
        """Inspect ALL 263,399 human_decisions (including notDarrell rows dropped before human_messages)."""
        cur = self.cursor()
        where: list[str] = ["1=1"]
        params: list[Any] = []

        authors = _multi_param(qs, "author")
        if authors:
            where.append(f"d.author IN ({','.join(['?'] * len(authors))})")
            params.extend(authors)
        signals = _multi_param(qs, "signal")
        if signals:
            where.append(f"d.signal IN ({','.join(['?'] * len(signals))})")
            params.extend(signals)
        modalities = _multi_param(qs, "modality")
        if modalities:
            where.append(f"d.modality IN ({','.join(['?'] * len(modalities))})")
            params.extend(modalities)
        vias = _multi_param(qs, "via")
        if vias:
            where.append(f"d.via IN ({','.join(['?'] * len(vias))})")
            params.extend(vias)
        rules = _multi_param(qs, "rule")
        if rules:
            where.append(f"d.rule IN ({','.join(['?'] * len(rules))})")
            params.extend(rules)
        products = _multi_param(qs, "product")
        if products:
            where.append(f"e.product IN ({','.join(['?'] * len(products))})")
            params.extend(products)
        q = _first_param(qs, "q")
        if q:
            where.append("(contains(lower(coalesce(d.text_typed,'')), ?) OR contains(lower(coalesce(e.text,'')), ?))")
            ql = q.lower()
            params.extend([ql, ql])
        if _first_param(qs, "hasRemovedSpans") == "true":
            where.append("d.removed_spans IS NOT NULL AND d.removed_spans != '' AND d.removed_spans != '[]'")

        date_from = _first_param(qs, "dateFrom")
        date_to = _first_param(qs, "dateTo")
        _append_utc_date_bounds("e.ts_utc", "e.ts_utc", date_from, date_to, where, params)

        note_ids = self._matching_note_ids(
            "event",
            _first_param(qs, "hasNotes"),
            _first_param(qs, "noteTag"),
            _first_param(qs, "noteVerdict"),
            _first_param(qs, "authorOverride"),
            _first_param(qs, "sftStatus"),
            _first_param(qs, "evalStatus"),
            _first_param(qs, "ruleBug"),
        )
        if note_ids is not None:
            if not note_ids:
                if _ids_only:
                    return {"total": 0, "ids": [], "truncated": False}
                return {"scope": "all_decisions", "total": 0, "items": [], "queryMs": round((time.perf_counter() - t0) * 1000, 1)}
            ids_sorted = sorted(note_ids)
            where.append(f"d.event_id IN ({','.join(['?'] * len(ids_sorted))})")
            params.extend(ids_sorted)

        limit = _int_param(qs, "limit", 50, 1, 200)
        offset = _int_param(qs, "offset", 0, 0, 500000)
        where_sql = " AND ".join(where)

        total = int(
            cur.execute(
                f"SELECT count(*) FROM human_decisions d JOIN events e USING (event_id) WHERE {where_sql}",
                params,
            ).fetchone()[0]
        )
        if _ids_only:
            cap = max(1, min(int(_ids_limit), 10_000))
            id_rows = cur.execute(
                f"""
                SELECT d.event_id
                FROM human_decisions d
                JOIN events e USING (event_id)
                WHERE {where_sql}
                ORDER BY e.ts_utc DESC NULLS LAST, e.seq DESC
                LIMIT ?
                """,
                params + [cap],
            ).fetchall()
            ids = [r[0] for r in id_rows]
            return {"total": total, "ids": ids, "truncated": total > len(ids)}
        rows = cur.execute(
            f"""
            SELECT d.event_id, e.product, e.client, e.host, e.session_id, e.session_title, e.seq, e.ts_utc,
                   e.on_main_path, d.author, d.signal, d.modality, d.via, d.rule, d.copy_of,
                   left(coalesce(d.text_typed, ''), 500),
                   left(coalesce(e.text, ''), 500),
                   length(coalesce(d.pasted_text, '')),
                   d.removed_spans, e.attachments, e.lake_path,
                   (sf.secret_kind IS NOT NULL) AS has_secret
            FROM human_decisions d
            JOIN events e USING (event_id)
            LEFT JOIN secret_flags sf USING (event_id)
            WHERE {where_sql}
            ORDER BY e.ts_utc DESC NULLS LAST, e.seq DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()

        all_notes = self._notes_snapshot()
        items = []
        for r in rows:
            eid = r[0]
            rem = _json_maybe(r[18])
            att = _json_maybe(r[19])
            items.append(
                {
                    "id": eid,
                    "product": r[1],
                    "client": r[2] or "",
                    "host": r[3] or "",
                    "sessionId": r[4],
                    "sessionTitle": r[5] or "",
                    "seq": int(r[6] or 0),
                    "tsUtc": _iso(r[7]),
                    "onMainPath": bool(r[8]),
                    "author": r[9] or "",
                    "signal": r[10] or "",
                    "modality": r[11] or "",
                    "via": r[12] or "",
                    "rule": r[13] or "",
                    "copyOf": r[14],
                    "textTyped": r[15] or "",
                    "textRaw": r[16] or "",
                    "pastedChars": int(r[17] or 0),
                    "removedSpansCount": len(rem) if isinstance(rem, list) else (1 if rem else 0),
                    "attachmentsCount": len(att) if isinstance(att, list) else (1 if att else 0),
                    "modelBefore": "",
                    "modelAfter": "",
                    "toolCallsAfter": 0,
                    "modelMessagesAfter": 0,
                    "replyPreview": "",
                    "chars": len(r[15] or r[16] or ""),
                    "isCanonical": False,
                    "hasSecret": bool(r[21]),
                    "contextHasSecret": False,
                    "piiKinds": [],
                    "snapshot": _snapshot_from_lake(r[20]),
                    "turnIndex": None,
                    "ftsScore": None,
                    "labels": self.labels_by_event.get(eid, []),
                    "benchmark": self.benchmark_by_id.get(eid),
                    "evalRuns": self.eval_by_id.get(eid, []),
                    "note": all_notes.get(("event", eid)),
                }
            )
        return {
            "scope": "all_decisions",
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": items,
            "queryMs": round((time.perf_counter() - t0) * 1000, 1),
        }

    def query_events(
        self,
        qs: dict[str, list[str]],
        _ids_only: bool = False,
        _ids_limit: int = 5000,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not self.warehouse_ready:
            self.try_attach_warehouse()
        if not self.warehouse_ready:
            if _ids_only:
                return {"ids": [], "total": 0, "truncated": False}
            return {"total": 0, "items": [], "warehouseReady": False, "queryMs": round((time.perf_counter() - t0) * 1000, 1)}
        cur = self.cursor()
        where: list[str] = ["1=1"]
        params: list[Any] = []
        joins: list[str] = []

        products = _multi_param(qs, "product")
        if products:
            where.append(f"e.product IN ({','.join(['?'] * len(products))})")
            params.extend(products)
        hosts = _multi_param(qs, "host")
        if hosts:
            where.append(f"e.host IN ({','.join(['?'] * len(hosts))})")
            params.extend(hosts)
        clients = _multi_param(qs, "client")
        if clients:
            where.append(f"e.client IN ({','.join(['?'] * len(clients))})")
            params.extend(clients)
        snapshots = _multi_param(qs, "snapshot")
        if snapshots:
            where.append(f"{_sql_snapshot_expr('e.lake_path')} IN ({','.join(['?'] * len(snapshots))})")
            params.extend(snapshots)
        session_id = _first_param(qs, "sessionId")
        if session_id:
            where.append("e.session_id = ?")
            params.append(session_id)
        roles = _multi_param(qs, "role")
        if roles:
            where.append(f"e.role IN ({','.join(['?'] * len(roles))})")
            params.extend(roles)
        kinds = _multi_param(qs, "kind")
        if kinds:
            where.append(f"e.kind IN ({','.join(['?'] * len(kinds))})")
            params.extend(kinds)
        model = _first_param(qs, "model")
        if model:
            where.append("e.model = ?")
            params.append(model)

        on_main = _first_param(qs, "onMainPath", "all")
        if on_main == "true":
            where.append("e.on_main_path = true")
        elif on_main == "false":
            where.append("coalesce(e.on_main_path, false) = false")

        is_sub = _first_param(qs, "isSubagent", "all")
        if is_sub == "only":
            where.append("e.is_subagent = true")
        elif is_sub == "exclude":
            where.append("coalesce(e.is_subagent, false) = false")

        secret_kinds = _multi_param(qs, "secretKind")
        has_secret = _first_param(qs, "hasSecret", "all")
        if secret_kinds:
            where.append(
                f"EXISTS (SELECT 1 FROM secret_flags sf WHERE sf.event_id = e.event_id "
                f"AND sf.secret_kind IN ({','.join(['?'] * len(secret_kinds))}))"
            )
            params.extend(secret_kinds)
        elif has_secret == "true":
            where.append("EXISTS (SELECT 1 FROM secret_flags sf WHERE sf.event_id = e.event_id)")

        authors = _multi_param(qs, "author")
        rules = _multi_param(qs, "rule")
        if authors or rules:
            dec_conds = ["d.event_id = e.event_id"]
            if authors:
                dec_conds.append(f"d.author IN ({','.join(['?'] * len(authors))})")
                params.extend(authors)
            if rules:
                dec_conds.append(f"d.rule IN ({','.join(['?'] * len(rules))})")
                params.extend(rules)
            where.append(f"EXISTS (SELECT 1 FROM human_decisions d WHERE {' AND '.join(dec_conds)})")

        tool_name = _first_param(qs, "tool")
        if tool_name:
            where.append("contains(lower(coalesce(json_extract_string(e.source_flags, '$.tool'), '')), ?)")
            params.append(tool_name.lower())

        date_from = _first_param(qs, "dateFrom")
        date_to = _first_param(qs, "dateTo")
        _append_utc_date_bounds("e.ts_utc", "e.ts_utc", date_from, date_to, where, params)

        q = _first_param(qs, "q")
        if q:
            # Support quoted phrases, space-separated AND terms, and tool:/model:/session:/kind:/role: prefixes
            q_strip = q.strip()
            import shlex
            try:
                terms = [t.strip() for t in shlex.split(q_strip) if t.strip()]
            except ValueError:
                terms = [t.strip() for t in q_strip.split() if t.strip()]
            for raw_term in terms[:8]:
                tl = raw_term.lower()
                if tl.startswith("tool:") and len(tl) > 5:
                    where.append("contains(lower(coalesce(json_extract_string(e.source_flags, '$.tool'), '')), ?)")
                    params.append(tl[5:].strip())
                elif tl.startswith("session:") and len(tl) > 8:
                    where.append("contains(lower(coalesce(e.session_id, '')), ?)")
                    params.append(tl[8:].strip())
                elif tl.startswith("model:") and len(tl) > 6:
                    where.append("contains(lower(coalesce(e.model, '')), ?)")
                    params.append(tl[6:].strip())
                elif tl.startswith("kind:") and len(tl) > 5:
                    where.append("lower(coalesce(e.kind, '')) = ?")
                    params.append(tl[5:].strip())
                elif tl.startswith("role:") and len(tl) > 5:
                    where.append("lower(coalesce(e.role, '')) = ?")
                    params.append(tl[5:].strip())
                else:
                    where.append(
                        "(contains(lower(coalesce(e.text, '')), ?) "
                        "OR contains(lower(coalesce(e.model, '')), ?) "
                        "OR contains(lower(coalesce(e.session_id, '')), ?))"
                    )
                    params.extend([tl, tl, tl])

        has_labels = _first_param(qs, "hasLabels")
        if has_labels == "true":
            eids = sorted(self.labels_by_event.keys())
            if not eids:
                if _ids_only:
                    return {"total": 0, "ids": [], "truncated": False}
                return {"total": 0, "items": [], "queryMs": round((time.perf_counter() - t0) * 1000, 1)}
            where.append(f"e.event_id IN ({','.join(['?'] * len(eids))})")
            params.extend(eids)

        ev_note_ids = self._matching_note_ids(
            "event",
            _first_param(qs, "hasNotes"),
            _first_param(qs, "noteTag"),
            _first_param(qs, "noteVerdict"),
            _first_param(qs, "authorOverride"),
            _first_param(qs, "sftStatus"),
            _first_param(qs, "evalStatus"),
            _first_param(qs, "ruleBug"),
        )
        if ev_note_ids is not None:
            if not ev_note_ids:
                if _ids_only:
                    return {"total": 0, "ids": [], "truncated": False}
                return {"total": 0, "items": [], "queryMs": round((time.perf_counter() - t0) * 1000, 1)}
            nids = sorted(ev_note_ids)
            where.append(f"e.event_id IN ({','.join(['?'] * len(nids))})")
            params.extend(nids)

        limit = _int_param(qs, "limit", 50, 1, 200)
        offset = _int_param(qs, "offset", 0, 0, 1000000)
        sort_key = _first_param(qs, "sort", "ts_desc")
        order_sql = {
            "ts_desc": "e.ts_utc DESC NULLS LAST, e.seq DESC",
            "ts_asc": "e.ts_utc ASC NULLS LAST, e.seq ASC",
            "seq_asc": "e.seq ASC",
        }.get(sort_key, "e.ts_utc DESC NULLS LAST, e.seq DESC")

        where_sql = " AND ".join(where)

        # Count directly on events (semi-joins via EXISTS never multiply rows)
        if where == ["1=1"]:
            total = int(cur.execute("SELECT count(*) FROM events").fetchone()[0])
        else:
            total = int(
                cur.execute(
                    f"SELECT count(*) FROM events e WHERE {where_sql}",
                    params,
                ).fetchone()[0]
            )

        if _ids_only:
            cap = max(1, min(int(_ids_limit), 10_000))
            id_rows = cur.execute(
                f"""
                SELECT e.event_id
                FROM events e
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ?
                """,
                params + [cap],
            ).fetchall()
            ids = [r[0] for r in id_rows]
            return {"total": total, "ids": ids, "truncated": total > len(ids)}

        # Page first on events, then enrich ONLY the returned page rows
        outer_order_sql = order_sql.replace("e.", "p.")
        rows = cur.execute(
            f"""
            WITH page AS (
                SELECT e.event_id, e.product, e.client, e.host, e.session_id, e.session_title,
                       e.is_subagent, e.seq, e.on_main_path, e.ts_utc, e.role, e.kind, e.model,
                       left(coalesce(nullif(e.text, ''), e.content_json, ''), 420) AS text_preview,
                       greatest(length(coalesce(e.text, '')), length(coalesce(e.content_json, ''))) AS text_len,
                       e.cwd, e.lake_path, e.source_flags
                FROM events e
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
            )
            SELECT p.event_id, p.product, p.client, p.host, p.session_id, p.session_title,
                   p.is_subagent, p.seq, p.on_main_path, p.ts_utc, p.role, p.kind, p.model,
                   p.text_preview, p.text_len, p.cwd, p.lake_path,
                   d.author, d.signal, d.modality, d.rule,
                   sf.secret_kind,
                   json_extract_string(p.source_flags, '$.tool') AS tool_name
            FROM page p
            LEFT JOIN human_decisions d ON d.event_id = p.event_id
            LEFT JOIN (
                SELECT event_id, string_agg(DISTINCT secret_kind, ', ') AS secret_kind
                FROM secret_flags
                GROUP BY event_id
            ) sf ON sf.event_id = p.event_id
            ORDER BY {outer_order_sql}
            """,
            params + [limit, offset],
        ).fetchall()

        all_notes = self._notes_snapshot()
        items = []
        for r in rows:
            eid = r[0]
            items.append(
                {
                    "eventId": eid,
                    "product": r[1],
                    "client": r[2] or "",
                    "host": r[3] or "",
                    "sessionId": r[4],
                    "sessionTitle": r[5] or "",
                    "isSubagent": bool(r[6]),
                    "seq": int(r[7] or 0),
                    "onMainPath": bool(r[8]),
                    "tsUtc": _iso(r[9]),
                    "role": r[10] or "",
                    "kind": r[11] or "",
                    "model": r[12] or "",
                    "textPreview": r[13] or "",
                    "textLen": int(r[14] or 0),
                    "cwd": r[15] or "",
                    "snapshot": _snapshot_from_lake(r[16]),
                    "author": r[17] or "",
                    "signal": r[18] or "",
                    "modality": r[19] or "",
                    "rule": r[20] or "",
                    "secretKind": r[21] or "",
                    "tool": r[22] or "",
                    "labels": self.labels_by_event.get(eid, []),
                    "benchmark": self.benchmark_by_id.get(eid),
                    "note": all_notes.get(("event", eid)),
                }
            )

        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": items,
            "queryMs": round((time.perf_counter() - t0) * 1000, 1),
        }

    def _db_signature(self) -> tuple[int, int]:
        st = self.db_path.stat()
        return (st.st_mtime_ns, st.st_size)

    def get_events_histogram(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        """All-time event counts per provider per week or month, plus the untimed bin and kind shares.

        Read-only. Computed once per (bucket, kind) and reused until the database file changes.
        """
        t0 = time.perf_counter()
        bucket = _first_param(qs, "bucket", "week") or "week"
        if bucket not in HISTOGRAM_BUCKETS:
            return {
                "error": f"bucket must be one of {', '.join(HISTOGRAM_BUCKETS)}; got {bucket!r}",
                "status": 400,
            }
        scope = _first_param(qs, "scope", "events") or "events"
        if scope not in HISTOGRAM_SCOPES:
            return {
                "error": f"scope must be one of {', '.join(HISTOGRAM_SCOPES)}; got {scope!r}",
                "status": 400,
            }
        kind: str | None = _first_param(qs, "kind") or None
        if kind is not None and kind not in HISTOGRAM_KIND_IDS:
            return {
                "error": f"kind must be one of {', '.join(HISTOGRAM_KIND_IDS)}; got {kind!r}",
                "status": 400,
            }
        if scope != "events":
            kind = None
        if not self.warehouse_ready:
            self.try_attach_warehouse()
        if not self.warehouse_ready:
            empty_series = {fam: [] for fam in HISTOGRAM_PROVIDERS}
            empty_counts = {fam: 0 for fam in HISTOGRAM_PROVIDERS}
            return {
                "warehouseReady": False,
                "bucket": bucket,
                "scope": scope,
                "kind": kind,
                "bucketStarts": [],
                "providers": empty_series,
                "providerTotals": dict(empty_counts),
                "maxBucketCount": 0,
                "untimed": {"total": 0, "providers": dict(empty_counts)},
                "kinds": [
                    {"id": cid, "label": label, "count": 0}
                    for cid, label in HISTOGRAM_KIND_CATEGORIES
                ],
                "otherKinds": {"count": 0, "values": []},
                "totalEvents": 0,
                "firstTs": None,
                "lastTs": None,
                "queryMs": round((time.perf_counter() - t0) * 1000, 1),
            }

        signature = self._db_signature()
        key = (scope, bucket, kind)
        with self._histogram_lock:
            if self._histogram_signature != signature:
                self._histogram_signature = signature
                self._histogram_rows.clear()
                self._histogram_cache.clear()
            hit = self._histogram_cache.get(key)
            rows = self._histogram_rows.get(scope)

        if hit is not None:
            out = dict(hit)
            out["cached"] = True
            out["queryMs"] = round((time.perf_counter() - t0) * 1000, 1)
            return out

        if rows is None:
            rows = self.cursor().execute(HISTOGRAM_SCOPES[scope]).fetchall()
        payload = build_events_histogram(rows, bucket, kind)
        payload["scope"] = scope
        payload["generatedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with self._histogram_lock:
            if self._histogram_signature == signature:
                self._histogram_rows[scope] = rows
                self._histogram_cache[key] = payload

        out = dict(payload)
        out["cached"] = False
        out["queryMs"] = round((time.perf_counter() - t0) * 1000, 1)
        return out

    def resolve_matching_ids(
        self,
        filter_mode: str,
        filter_query: dict[str, Any],
        max_items: int = 5000,
    ) -> dict[str, Any]:
        qs: dict[str, list[str]] = {}
        for k, v in (filter_query or {}).items():
            if v is None or v == "":
                continue
            if isinstance(v, list):
                vals = [str(x) for x in v if x is not None and str(x) != ""]
                if vals:
                    qs[k] = vals
            elif isinstance(v, bool):
                qs[k] = ["true" if v else "false"]
            else:
                qs[k] = [str(v)]
        cap = max(1, min(int(max_items), 10_000))
        if filter_mode == "messages":
            return self.query_messages(qs, _ids_only=True, _ids_limit=cap)
        if filter_mode == "events":
            return self.query_events(qs, _ids_only=True, _ids_limit=cap)
        raise ValueError(f"Unsupported filterMode: {filter_mode}")

    def get_session(self, product: str, session_id: str, qs: dict[str, list[str]]) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not self.warehouse_ready:
            self.try_attach_warehouse()
        if not self.warehouse_ready:
            return {"error": "Warehouse not initialized yet", "warehouseReady": False, "status": 404}
        cur = self.cursor()

        srow = cur.execute(
            """
            SELECT product, session_id, title, account, host, client, is_subagent,
                   parent_session_id, cwd, first_ts, last_ts, events, darrell_prompts,
                   models, lake_path
            FROM sessions
            WHERE product = ? AND session_id = ?
            """,
            [product, session_id],
        ).fetchone()
        if not srow:
            return {"error": f"Session not found: {product}:{session_id}", "status": 404}

        # Walk up to root parent and fetch entire session family tree (ancestors + descendants)
        root_id = session_id
        seen = {root_id}
        for _ in range(16):
            prow = cur.execute(
                "SELECT parent_session_id FROM sessions WHERE product = ? AND session_id = ?",
                [product, root_id],
            ).fetchone()
            if not prow or not prow[0] or prow[0] in seen:
                break
            root_id = prow[0]
            seen.add(root_id)

        # BFS down from root_id to collect full tree (cap 120 nodes)
        tree_nodes: list[dict[str, Any]] = []
        queue = [(root_id, 0)]
        visited = {root_id}
        while queue and len(tree_nodes) < 120:
            cid, depth = queue.pop(0)
            nrow = cur.execute(
                """
                SELECT session_id, parent_session_id, title, is_subagent, events,
                       darrell_prompts, first_ts, last_ts, models
                FROM sessions WHERE product = ? AND session_id = ?
                """,
                [product, cid],
            ).fetchone()
            if nrow:
                tree_nodes.append(
                    {
                        "sessionId": nrow[0],
                        "parentSessionId": nrow[1],
                        "title": nrow[2] or "",
                        "isSubagent": bool(nrow[3]),
                        "events": int(nrow[4] or 0),
                        "darrellPrompts": int(nrow[5] or 0),
                        "firstTs": _iso(nrow[6]),
                        "lastTs": _iso(nrow[7]),
                        "models": [m for m in (nrow[8] or []) if m],
                        "depth": depth,
                        "isCurrent": nrow[0] == session_id,
                    }
                )
            kids = cur.execute(
                """
                SELECT session_id FROM sessions
                WHERE product = ? AND parent_session_id = ?
                ORDER BY first_ts ASC NULLS LAST
                """,
                [product, cid],
            ).fetchall()
            for (kid_id,) in kids:
                if kid_id not in visited:
                    visited.add(kid_id)
                    queue.append((kid_id, depth + 1))

        # Fetch ALL events for this session sequentially (joined with decisions, human_messages, secret_flags)
        ev_rows = cur.execute(
            """
            SELECT e.event_id, e.seq, e.native_id, e.parent_native_id, e.on_main_path,
                   e.ts_utc, e.role, e.kind, e.model, e.text, e.content_json,
                   e.attachments, e.source_flags, e.cwd, e.git_branch, e.lake_path, e.locator,
                   d.author, d.signal, d.modality, d.via, d.rule, d.copy_of,
                   d.text_typed, d.pasted_text, d.removed_spans,
                   hm.is_canonical, hm.turn_index, hm.has_secret, hm.context_has_secret,
                   hm.pii_kinds, hm.model_before, hm.model_after, hm.tool_calls_after,
                   sf.secret_kind
            FROM events e
            LEFT JOIN human_decisions d USING (event_id)
            LEFT JOIN human_messages hm ON hm.human_id = e.event_id
            LEFT JOIN (
                SELECT event_id, string_agg(DISTINCT secret_kind, ',') AS secret_kind
                FROM secret_flags
                GROUP BY event_id
            ) sf USING (event_id)
            WHERE e.product = ? AND e.session_id = ?
            ORDER BY e.seq ASC
            """,
            [product, session_id],
        ).fetchall()

        all_notes = self._notes_snapshot()
        limit = _int_param(qs, "limit", 600, 1, 5000)
        offset_param = _opt_int(qs, "offset")
        focus_seq = _opt_int(qs, "focusSeq")
        if offset_param is not None:
            offset = max(0, min(100000, offset_param))
        elif focus_seq is not None and ev_rows:
            target_idx = 0
            for idx, r in enumerate(ev_rows):
                if int(r[1] or 0) >= focus_seq:
                    target_idx = idx
                    break
            offset = max(0, target_idx - 25)
        else:
            offset = 0

        # Build lightweight minimap across EVERY event in the session, plus rich events slice
        minimap = []
        kind_counts: Counter[str] = Counter()
        role_counts: Counter[str] = Counter()
        author_counts: Counter[str] = Counter()
        secret_count = 0
        pii_count = 0
        label_count = 0
        benchmark_count = 0

        for idx, r in enumerate(ev_rows):
            eid = r[0]
            role = r[6] or ""
            kind = r[7] or ""
            author = r[17] or ""
            has_sec = bool(r[28] or r[34])
            pii = list(r[30] or [])
            lbls = self.labels_by_event.get(eid, [])
            bench = self.benchmark_by_id.get(eid)
            role_counts[role] += 1
            kind_counts[kind] += 1
            if author:
                author_counts[author] += 1
            if has_sec:
                secret_count += 1
            if pii:
                pii_count += 1
            if lbls:
                label_count += 1
            if bench:
                benchmark_count += 1
            minimap.append(
                {
                    "idx": idx,
                    "seq": int(r[1] or 0),
                    "eventId": eid,
                    "role": role,
                    "kind": kind,
                    "author": author,
                    "signal": r[18] or "",
                    "isCanonical": bool(r[26]),
                    "onMainPath": bool(r[4]),
                    "hasSecret": has_sec,
                    "hasPii": bool(pii),
                    "hasLabel": bool(lbls),
                    "benchmarkSplit": bench["split"] if bench else "",
                    "chars": len(r[9] or ""),
                }
            )

        sliced = ev_rows[offset : offset + limit]
        events_out = []
        INLINE_TEXT_CAP = 250_000
        INLINE_JSON_CAP = 250_000
        for r in sliced:
            eid = r[0]
            raw_text = r[9] or ""
            cjson = r[10]
            # Deliver 99.9%+ of all traces completely untruncated inline; only bound
            # extreme >250KB binary/dump blobs with one-click inline fetch from /api/event.
            content_preview = None
            content_bytes = len(cjson) if isinstance(cjson, str) else 0
            content_truncated = False
            if content_bytes and content_bytes <= INLINE_JSON_CAP:
                content_preview = _json_maybe(cjson)
            elif content_bytes > INLINE_JSON_CAP:
                content_truncated = True
                content_preview = {
                    "_truncated": True,
                    "_bytes": content_bytes,
                    "_snippet": cjson[:16_000],
                }

            events_out.append(
                {
                    "eventId": eid,
                    "seq": int(r[1] or 0),
                    "nativeId": r[2] or "",
                    "parentNativeId": r[3] or "",
                    "onMainPath": bool(r[4]),
                    "tsUtc": _iso(r[5]),
                    "role": r[6] or "",
                    "kind": r[7] or "",
                    "model": r[8] or "",
                    "text": raw_text[:INLINE_TEXT_CAP],
                    "textTruncated": len(raw_text) > INLINE_TEXT_CAP,
                    "textChars": len(raw_text),
                    "contentJson": content_preview,
                    "contentTruncated": content_truncated,
                    "contentBytes": content_bytes,
                    "attachments": _json_maybe(r[11]),
                    "sourceFlags": _json_maybe(r[12]),
                    "cwd": r[13] or "",
                    "gitBranch": r[14] or "",
                    "lakePath": r[15] or "",
                    "locator": r[16] or "",
                    "decision": (
                        {
                            "author": r[17] or "",
                            "signal": r[18] or "",
                            "modality": r[19] or "",
                            "via": r[20] or "",
                            "rule": r[21] or "",
                            "copyOf": r[22],
                            "textTyped": (r[23] or "")[:INLINE_TEXT_CAP],
                            "pastedText": (r[24] or "")[:INLINE_TEXT_CAP],
                            "pastedChars": len(r[24] or ""),
                            "removedSpans": _json_maybe(r[25]),
                        }
                        if r[17] is not None
                        else None
                    ),
                    "isCanonical": bool(r[26]),
                    "turnIndex": int(r[27]) if r[27] is not None else None,
                    "hasSecret": bool(r[28] or r[34]),
                    "contextHasSecret": bool(r[29]),
                    "piiKinds": list(r[30] or []),
                    "modelBefore": r[31] or "",
                    "modelAfter": r[32] or "",
                    "toolCallsAfter": int(r[33] or 0) if r[33] is not None else None,
                    "secretKind": r[34] or "",
                    "labels": self.labels_by_event.get(eid, []),
                    "benchmark": self.benchmark_by_id.get(eid),
                    "evalRuns": self.eval_by_id.get(eid, []),
                    "note": all_notes.get(("event", eid)),
                }
            )

        sess_key = f"{srow[0]}:{srow[1]}"
        return {
            "session": {
                "key": sess_key,
                "product": srow[0],
                "sessionId": srow[1],
                "title": srow[2] or "",
                "account": srow[3] or "",
                "host": srow[4] or "",
                "client": srow[5] or "",
                "isSubagent": bool(srow[6]),
                "parentSessionId": srow[7],
                "cwd": srow[8] or "",
                "firstTs": _iso(srow[9]),
                "lastTs": _iso(srow[10]),
                "eventsCount": len(ev_rows),
                "darrellPrompts": int(srow[12] or 0),
                "models": [m for m in (srow[13] or []) if m],
                "lakePath": srow[14] or "",
                "snapshot": _snapshot_from_lake(srow[14]),
                "note": all_notes.get(("session", sess_key)),
                "summary": {
                    "roles": dict(role_counts),
                    "kinds": dict(kind_counts),
                    "authors": dict(author_counts),
                    "secrets": secret_count,
                    "pii": pii_count,
                    "labels": label_count,
                    "benchmark": benchmark_count,
                },
            },
            "tree": tree_nodes,
            "totalEvents": len(ev_rows),
            "limit": limit,
            "offset": offset,
            "minimap": minimap,
            "events": events_out,
            "queryMs": round((time.perf_counter() - t0) * 1000, 1),
        }

    def get_event_detail(self, event_id: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not self.warehouse_ready:
            self.try_attach_warehouse()
        if not self.warehouse_ready:
            return {"error": "Warehouse not initialized yet", "warehouseReady": False, "status": 404}
        cur = self.cursor()
        r = cur.execute(
            """
            SELECT e.event_id, e.product, e.client, e.account, e.host, e.session_id, e.session_title,
                   e.parent_session_id, e.is_subagent, e.seq, e.native_id, e.parent_native_id,
                   e.on_main_path, e.ts_utc, e.role, e.kind, e.model, e.text, e.content_json,
                   e.attachments, e.source_flags, e.cwd, e.git_branch, e.lake_path, e.locator,
                   d.author, d.signal, d.modality, d.via, d.rule, d.copy_of,
                   d.text_typed, d.pasted_text, d.removed_spans,
                   hm.is_canonical, hm.turn_index, hm.has_secret, hm.context_has_secret,
                   hm.pii_kinds, hm.model_before, hm.model_after, hm.tool_calls_after,
                   hm.assistant_messages_after, hm.reply_final_text, hm.attached_text, hm.chars,
                   sf.secret_kind
            FROM events e
            LEFT JOIN human_decisions d USING (event_id)
            LEFT JOIN human_messages hm ON hm.human_id = e.event_id
            LEFT JOIN (
                SELECT event_id, string_agg(DISTINCT secret_kind, ',') AS secret_kind
                FROM secret_flags
                GROUP BY event_id
            ) sf USING (event_id)
            WHERE e.event_id = ?
            """,
            [event_id],
        ).fetchone()
        if not r:
            return {"error": f"Event not found: {event_id}", "status": 404}

        copy_of_info = None
        if r[30]:
            cr = cur.execute(
                "SELECT event_id, product, session_id, seq, ts_utc, left(coalesce(text,''), 200) FROM events WHERE event_id = ?",
                [r[30]],
            ).fetchone()
            if cr:
                copy_of_info = {
                    "eventId": cr[0],
                    "product": cr[1],
                    "sessionId": cr[2],
                    "seq": int(cr[3] or 0),
                    "tsUtc": _iso(cr[4]),
                    "textPreview": cr[5] or "",
                }

        all_notes = self._notes_snapshot()
        return {
            "event": {
                "eventId": r[0],
                "product": r[1],
                "client": r[2] or "",
                "account": r[3] or "",
                "host": r[4] or "",
                "sessionId": r[5],
                "sessionTitle": r[6] or "",
                "parentSessionId": r[7],
                "isSubagent": bool(r[8]),
                "seq": int(r[9] or 0),
                "nativeId": r[10] or "",
                "parentNativeId": r[11] or "",
                "onMainPath": bool(r[12]),
                "tsUtc": _iso(r[13]),
                "role": r[14] or "",
                "kind": r[15] or "",
                "model": r[16] or "",
                "text": r[17] or "",
                "contentJson": _json_maybe(r[18]),
                "attachments": _json_maybe(r[19]),
                "sourceFlags": _json_maybe(r[20]),
                "cwd": r[21] or "",
                "gitBranch": r[22] or "",
                "lakePath": r[23] or "",
                "locator": r[24] or "",
                "snapshot": _snapshot_from_lake(r[23]),
            },
            "decision": (
                {
                    "author": r[25] or "",
                    "signal": r[26] or "",
                    "modality": r[27] or "",
                    "via": r[28] or "",
                    "rule": r[29] or "",
                    "copyOf": r[30],
                    "copyOfInfo": copy_of_info,
                    "textTyped": r[31] or "",
                    "pastedText": r[32] or "",
                    "removedSpans": _json_maybe(r[33]),
                }
                if r[25] is not None
                else None
            ),
            "humanMessage": (
                {
                    "isCanonical": bool(r[34]),
                    "turnIndex": int(r[35]) if r[35] is not None else None,
                    "hasSecret": bool(r[36]),
                    "contextHasSecret": bool(r[37]),
                    "piiKinds": list(r[38] or []),
                    "modelBefore": r[39] or "",
                    "modelAfter": r[40] or "",
                    "toolCallsAfter": int(r[41] or 0),
                    "modelMessagesAfter": int(r[42] or 0),
                    "replyFinalText": r[43] or "",
                    "attachedText": r[44] or "",
                    "chars": int(r[45] or 0),
                }
                if r[34] is not None
                else None
            ),
            "secretKind": r[46] or "",
            "labels": self.labels_by_event.get(event_id, []),
            "benchmark": self.benchmark_by_id.get(event_id),
            "evalRuns": self.eval_by_id.get(event_id, []),
            "note": all_notes.get(("event", event_id)),
            "queryMs": round((time.perf_counter() - t0) * 1000, 1),
        }

    def export_notes_jsonl(self) -> str:
        all_notes = self._notes_snapshot()
        lines = [json.dumps(rec, ensure_ascii=False) for rec in all_notes.values()]
        return "\n".join(lines) + ("\n" if lines else "")

    def export_overrides_jsonl(self) -> str:
        """Export structured event overrides enriched with pipeline author/rule for rules & Benchmark V2."""
        all_notes = self._notes_snapshot()
        event_notes = {tid: rec for (tt, tid), rec in all_notes.items() if tt == "event"}
        if not event_notes:
            return ""
        cur = self.cursor()
        ids = sorted(event_notes.keys())
        rows = cur.execute(
            f"""
            SELECT e.event_id, e.product, e.session_id, e.seq, e.ts_utc,
                   d.author, d.signal, d.rule, hm.is_canonical
            FROM events e
            LEFT JOIN human_decisions d USING (event_id)
            LEFT JOIN human_messages hm ON hm.human_id = e.event_id
            WHERE e.event_id IN ({','.join(['?'] * len(ids))})
            """,
            ids,
        ).fetchall()
        meta_by_id = {
            r[0]: {
                "product": r[1],
                "sessionId": r[2],
                "seq": int(r[3] or 0),
                "tsUtc": _iso(r[4]),
                "pipelineAuthor": r[5] or "",
                "pipelineSignal": r[6] or "",
                "pipelineRule": r[7] or "",
                "pipelineCanonical": bool(r[8]) if r[8] is not None else False,
            }
            for r in rows
        }
        lines: list[str] = []
        for eid in ids:
            rec = dict(event_notes[eid])
            rec["pipeline"] = meta_by_id.get(eid)
            lines.append(json.dumps(rec, ensure_ascii=False))
        return "\n".join(lines) + "\n"


class _ConnectionStopEvent:
    """Per-connection stop signal that wakes early when server stops or SSE client closes."""

    def __init__(self, parent: threading.Event, sock: Any) -> None:
        self._parent = parent
        self._local = threading.Event()
        self._sock = sock

    def set(self) -> None:
        self._local.set()

    def _peer_closed(self) -> bool:
        sock = self._sock
        if sock is None:
            return False
        try:
            if sock.fileno() < 0:
                return True
            readable, _, _ = select.select([sock], [], [], 0)
            if readable:
                peek = sock.recv(1, socket.MSG_PEEK)
                if peek == b"":
                    return True
        except OSError:
            return True
        except (TypeError, ValueError):
            return False
        return False

    def is_set(self) -> bool:
        if self._local.is_set() or self._parent.is_set():
            return True
        if self._peer_closed():
            self._local.set()
            return True
        return False

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if timeout is None:
            while not self.is_set():
                self._parent.wait(timeout=0.5)
            return True
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if self.is_set():
                return True
            rem = deadline - time.monotonic()
            if rem <= 0:
                return self.is_set()
            self._parent.wait(timeout=min(0.5, rem))


def make_handler(
    engine: CorpusEngine,
    dist_dir: Path,
    teamup_service: teamupApi.TeamupApiService | None = None,
    live_controller: liveTeamupApi.LiveTeamupController | None = None,
    observability_service: observabilityEngine.ObservabilityService | None = None,
    studio_service: studioEngine.StudioService | None = None,
    rlvr_service: rlvrEngine.RlvrService | None = None,
    workbench_service: taskWorkbench.TaskWorkbenchEngine | None = None,
    skydive_service: skydiveApi.SkydiveMonitorService | None = None,
    shutdown_event: threading.Event | None = None,
) -> type[BaseHTTPRequestHandler]:
    tapi = teamup_service or teamupApi.TeamupApiService()
    live = live_controller or liveTeamupApi.LiveTeamupController(teamup_service=tapi)
    obs = observability_service or observabilityEngine.ObservabilityService(
        corpus_engine=engine,
        teamup_service=tapi,
    )
    studio = studio_service or studioEngine.StudioService(corpus_engine=engine)
    rlvr = rlvr_service or rlvrEngine.RlvrService()
    workbench = workbench_service or taskWorkbench.TaskWorkbenchEngine()
    skydive_svc = skydive_service or skydiveApi.SkydiveMonitorService(
        passthrough_status_fn=live.get_passthrough_status,
    )
    stop_event = shutdown_event or threading.Event()
    action_token = secrets.token_urlsafe(24)

    PHASE2_POST_PATHS = (
        "/api/teamup/launch",
        "/api/teamup/stop",
        "/api/teamup/anchor",
        "/api/teamup/steer",
        "/api/teamup/since-last-visit/ack",
        "/api/teamup/decision-card/act",
        "/api/passthrough/toggle",
        "/api/context-mode/toggle",
        "/api/terminal/popout",
        "/api/studio/adjudicate",
        "/api/studio/pair/grade",
        "/api/studio/replay",
        "/api/studio/replay/checkpoint",
        "/api/studio/versions/promote",
        "/api/studio/versions/rollback",
        "/api/studio/adapters/normalize",
        "/api/studio/rlvr/package",
        "/api/studio/rlvr/stage",
        "/api/studio/workbench/task/save",
        "/api/studio/workbench/task/revert",
        "/api/studio/workbench/task/verify",
        "/api/watcher/draft",
        "/api/live/session/send",
        "/api/live/session/interrupt",
        "/api/live/chat/start",
        "/api/skydive/control",
        "/api/skydive/approvals",
        "/api/skydive/messages-policy",
        "/api/skydive/observation-blocklist",
        "/api/skydive/preferences",
        "/api/skydive/backup-now",
    )

    class InspectorHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30.0
        ACTION_TOKEN = action_token

        def end_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", SECURITY_CSP)
            super().end_headers()

        def log_message(self, fmt: str, *args: Any) -> None:
            # Quiet standard stderr access log unless INSPECTOR_VERBOSE=1
            if os.environ.get("INSPECTOR_VERBOSE") == "1":
                super().log_message(fmt, *args)

        def _send_bytes(
            self,
            body: bytes,
            content_type: str,
            status: int = 200,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            accept_enc = self.headers.get("Accept-Encoding", "")
            compressed = False
            if len(body) > 2048 and "gzip" in accept_enc:
                body = gzip.compress(body, compresslevel=5)
                compressed = True
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if not extra_headers or "Cache-Control" not in extra_headers:
                self.send_header("Cache-Control", "no-store")
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(
            self,
            obj: Any,
            status: int = 200,
            *,
            close_connection: bool = False,
        ) -> None:
            raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            extra = {"Connection": "close"} if close_connection else None
            if close_connection:
                self.close_connection = True
            self._send_bytes(raw, "application/json; charset=utf-8", status=status, extra_headers=extra)

        @staticmethod
        def _http_status(res: Any, default: int = 200) -> int:
            if isinstance(res, dict):
                raw = res.get("status")
                if isinstance(raw, int) and not isinstance(raw, bool):
                    return raw
            return default

        def _send_sse(self, chunks: Any, on_close: Any = None) -> None:
            self.close_connection = True
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")
                self.end_headers()
                for chunk in chunks:
                    if stop_event.is_set():
                        return
                    data = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
                    self.wfile.write(data)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return
            finally:
                if callable(on_close):
                    try:
                        on_close()
                    except Exception:
                        pass
                close_fn = getattr(chunks, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

        def do_GET(self) -> None:
            loop_ok, loop_err = liveTeamupApi.validate_loopback_request(self.headers)
            if not loop_ok:
                self._send_json({"ok": False, "error": loop_err}, status=403, close_connection=True)
                return

            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            try:
                if path == "/api/health":
                    if not engine.warehouse_ready:
                        engine.try_attach_warehouse()
                    self._send_json(
                        {
                            "ok": True,
                            "db": engine.db_path.name,
                            "warehouseReady": engine.warehouse_ready,
                        }
                    )
                    return
                if path == "/api/session-token":
                    sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                    if sfs and sfs not in ("same-origin", "none"):
                        self._send_json(
                            {"ok": False, "error": f"Forbidden Sec-Fetch-Site for session token: {sfs}"},
                            status=403,
                            close_connection=True,
                        )
                        return
                    self._send_json({"ok": True, "token": action_token})
                    return
                if path == "/api/meta":
                    self._send_json(engine.get_meta(refresh=_first_param(qs, "refresh") == "1"))
                    return
                if path == "/api/sessions":
                    self._send_json(engine.query_sessions(qs))
                    return
                if path == "/api/messages":
                    self._send_json(engine.query_messages(qs))
                    return
                if path == "/api/events":
                    self._send_json(engine.query_events(qs))
                    return
                if path == "/api/events/histogram":
                    res = engine.get_events_histogram(qs)
                    self._send_json(res, status=int(res.get("status", 200)))
                    return
                if path == "/api/session":
                    prod = _first_param(qs, "product")
                    sid = _first_param(qs, "sessionId")
                    if not prod or not sid:
                        self._send_json({"error": "product and sessionId are required"}, status=400)
                        return
                    res = engine.get_session(prod, sid, qs)
                    self._send_json(res, status=int(res.get("status", 200)))
                    return
                if path == "/api/event":
                    eid = _first_param(qs, "eventId")
                    if not eid:
                        self._send_json({"error": "eventId is required"}, status=400)
                        return
                    res = engine.get_event_detail(eid)
                    self._send_json(res, status=int(res.get("status", 200)))
                    return
                if path == "/api/teamups":
                    self._send_json(tapi.list_teamups(qs))
                    return
                if path == "/api/teamup":
                    root_id = _first_param(qs, "rootId")
                    if not root_id:
                        self._send_json({"error": "rootId is required"}, status=400)
                        return
                    res = tapi.get_teamup(root_id, qs)
                    self._send_json(res, status=int(res.get("status", 200)))
                    return
                if path == "/api/integrity":
                    pt_running = bool(live.get_passthrough_status().get("running"))
                    integrity_payload = tapi.get_integrity(passthrough_running=pt_running)
                    if isinstance(integrity_payload, dict):
                        integrity_payload["contextMode"] = live.get_context_mode_status()
                    self._send_json(integrity_payload)
                    return
                if path == "/api/observability":
                    if not engine.warehouse_ready:
                        engine.try_attach_warehouse()
                    if not engine.warehouse_ready:
                        self._send_json({"ok": True, "warehouseReady": False, "empty": True, "days": _int_param(qs, "days", 14, 1, 90)})
                        return
                    days = _int_param(qs, "days", 14, 1, 90)
                    refresh = _first_param(qs, "refresh") == "1"
                    self._send_json(obs.get_snapshot(days=days, refresh=refresh))
                    return
                if path == "/api/studio/overview":
                    if not engine.warehouse_ready:
                        engine.try_attach_warehouse()
                    if not engine.warehouse_ready:
                        self._send_json({"ok": True, "warehouseReady": False, "empty": True})
                        return
                    self._send_json(studio.get_overview())
                    return
                if path == "/api/studio/pairs":
                    if not engine.warehouse_ready:
                        engine.try_attach_warehouse()
                    if not engine.warehouse_ready:
                        self._send_json({"ok": True, "warehouseReady": False, "dpo": [], "rlvr": [], "signals": []})
                        return
                    res = studio.mine_training_pairs(
                        limit_dpo=_int_param(qs, "limit", 24, 1, 200),
                        limit_rlvr=_int_param(qs, "rlvrLimit", 18, 1, 200),
                        limit_signals=_int_param(qs, "signalsLimit", 24, 1, 200),
                        offset_dpo=_int_param(qs, "offset", 0, 0, 500000),
                        offset_rlvr=_int_param(qs, "rlvrOffset", 0, 0, 500000),
                        offset_signals=_int_param(qs, "signalsOffset", 0, 0, 500000),
                        non_anthropic_only=_first_param(qs, "nonAnthropicOnly") in ("1", "true"),
                        product_filter=_first_param(qs, "product") or None,
                        search_query=_first_param(qs, "q") or None,
                        has_tools_both_sides=_first_param(qs, "toolsBothSides") in ("1", "true"),
                    )
                    self._send_json(res)
                    return
                if path == "/api/studio/episode":
                    hid = _first_param(qs, "humanId") or None
                    prod = _first_param(qs, "product") or ""
                    sid = _first_param(qs, "sessionId") or ""
                    seq_raw = _first_param(qs, "seq")
                    seq_val = int(seq_raw) if (seq_raw and seq_raw.lstrip("-").isdigit()) else None
                    res = studio.get_episode_inspection(
                        human_id=hid,
                        product=prod,
                        session_id=sid,
                        seq=seq_val,
                    )
                    self._send_json(res, status=int(res.get("status", 200)))
                    return
                if path == "/api/studio/revisions":
                    res = studio.store.list_judgment_revisions(
                        entity_id=_first_param(qs, "entityId") or None,
                        limit=_int_param(qs, "limit", 50, 1, 200),
                    )
                    self._send_json({"ok": True, **res})
                    return
                if path == "/api/studio/replay/checkpoints":
                    res = studio.store.list_checkpoint_replays(
                        limit=_int_param(qs, "limit", 20, 1, 100),
                    )
                    self._send_json({"ok": True, "items": res})
                    return
                if path == "/api/studio/replay":
                    res = studio.replay_correction(
                        item_id=_first_param(qs, "itemId") or None,
                        reveal_outcome=_first_param(qs, "reveal") in ("1", "true"),
                        cloud_safe_only=_first_param(qs, "cloudSafeOnly") in ("1", "true"),
                    )
                    self._send_json(res)
                    return
                if path == "/api/studio/lineage":
                    sid = _first_param(qs, "sourceEventId")
                    if not sid:
                        self._send_json({"ok": False, "error": "sourceEventId is required"}, status=400)
                        return
                    self._send_json({"ok": True, **studio.store.check_deletion_impact(sid)})
                    return
                if path == "/api/studio/rlvr/overview":
                    self._send_json(rlvr.get_overview())
                    return
                if path == "/api/studio/workbench/overview":
                    self._send_json(workbench.get_overview())
                    return
                if path == "/api/studio/workbench/tasks":
                    res = workbench.list_tasks(
                        collection=_first_param(qs, "collection") or "sanity32",
                        split=_first_param(qs, "split") or "train",
                        bucket=_first_param(qs, "bucket") or None,
                        q=_first_param(qs, "q") or None,
                        offset=_int_param(qs, "offset", 0, 0, 500000),
                        limit=_int_param(qs, "limit", 60, 1, 200),
                    )
                    self._send_json(res)
                    return
                if path == "/api/studio/workbench/task":
                    col = _first_param(qs, "collection") or "sanity32"
                    tid = _first_param(qs, "id") or ""
                    sp = _first_param(qs, "split") or "train"
                    if not tid:
                        self._send_json({"ok": False, "error": "id is required"}, status=400)
                        return
                    res = workbench.get_task_detail(collection=col, task_id=tid, split=sp)
                    self._send_json(res, status=int(res.get("status", 200)))
                    return
                if path == "/api/teamup/preflight":
                    self._send_json(live.get_preflight(qs))
                    return
                if path == "/api/teamup/live/status":
                    self._send_json(live.get_live_status(qs))
                    return
                if path == "/api/teamup/interventions":
                    res = live.get_interventions(qs)
                    self._send_json(res, status=self._http_status(res))
                    return
                if path == "/api/teamup/since-last-visit":
                    res = live.get_since_last_visit(qs)
                    self._send_json(res, status=self._http_status(res))
                    return
                if path == "/api/teamup/live/stream":
                    root_id = _first_param(qs, "rootId")
                    if not root_id:
                        self._send_json({"ok": False, "error": "rootId is required"}, status=400)
                        return
                    raw_since = _first_param(qs, "since") or str(self.headers.get("Last-Event-ID") or "0")
                    try:
                        since_val = max(0, int(raw_since))
                    except ValueError:
                        since_val = 0
                    raw_max = _first_param(qs, "maxEvents")
                    max_events = int(raw_max) if raw_max.isdigit() and int(raw_max) > 0 else None
                    stop_ev = threading.Event()
                    try:
                        self._send_sse(
                            live.iter_live_stream(
                                root_id,
                                since=since_val,
                                stop_event=stop_ev,
                                max_events=max_events,
                            )
                        )
                    finally:
                        stop_ev.set()
                    return
                if path == "/api/passthrough/status":
                    self._send_json(live.get_passthrough_status())
                    return
                if path == "/api/context-mode/status":
                    self._send_json(live.get_context_mode_status())
                    return
                if path == "/api/terminal/adapters":
                    res = live.get_terminal_adapters(qs)
                    self._send_json(res, status=self._http_status(res))
                    return
                if path == "/api/terminal/frame":
                    res = live.get_terminal_frame(qs)
                    self._send_json(res, status=self._http_status(res))
                    return
                if path == "/api/terminal/stream":
                    stop_ev = threading.Event()
                    try:
                        self._send_sse(live.iter_terminal_stream(qs, stop_event=stop_ev))
                    finally:
                        stop_ev.set()
                    return
                if path == "/api/live/sessions":
                    camera_safe = _first_param(qs, "cameraSafe").lower() in ("1", "true", "yes")
                    force_refresh = _first_param(qs, "refresh").lower() in ("1", "true", "yes")
                    raw_win = _first_param(qs, "windowMinutes") or "240"
                    try:
                        win_min = max(5, min(10_080, int(raw_win)))
                    except ValueError:
                        win_min = 240
                    term_disc = live.get_terminal_adapters(
                        {"cameraSafe": ["1" if camera_safe else "0"], "refresh": ["1" if force_refresh else "0"]}
                    )
                    roots_payload = tapi.list_teamups({"refresh": ["1" if force_refresh else "0"]})
                    res = liveSessionsApi.list_live_sessions(
                        window_minutes=win_min,
                        camera_safe=camera_safe,
                        terminal_discovery=term_disc,
                        teamup_roots=roots_payload.get("items") or [],
                    )
                    self._send_json(res)
                    return
                if path == "/api/live/session/tail":
                    raw_path = _first_param(qs, "path")
                    camera_safe = _first_param(qs, "cameraSafe").lower() in ("1", "true", "yes")
                    raw_limit = _first_param(qs, "limit") or "120"
                    raw_since = _first_param(qs, "sinceLine") or "0"
                    raw_cursor = _first_param(qs, "sinceCursor") or None
                    try:
                        lim = max(1, min(500, int(raw_limit)))
                    except ValueError:
                        lim = 120
                    try:
                        since_l = max(0, int(raw_since))
                    except ValueError:
                        since_l = 0
                    res = liveSessionsApi.tail_live_session(
                        raw_path,
                        limit=lim,
                        since_line=since_l,
                        since_cursor=raw_cursor,
                        camera_safe=camera_safe,
                    )
                    self._send_json(res, status=self._http_status(res))
                    return
                if path == "/api/live/session/stream":
                    raw_path = _first_param(qs, "path")
                    if not raw_path:
                        self._send_json({"ok": False, "error": "path is required"}, status=400)
                        return
                    camera_safe = _first_param(qs, "cameraSafe").lower() in ("1", "true", "yes")
                    raw_since = _first_param(qs, "sinceLine") or "0"
                    raw_cursor = _first_param(qs, "sinceCursor") or self.headers.get("Last-Event-ID") or None
                    try:
                        since_l = max(0, int(raw_since))
                    except ValueError:
                        since_l = 0
                    raw_max = _first_param(qs, "maxEvents")
                    max_events = int(raw_max) if raw_max.isdigit() and int(raw_max) > 0 else None
                    stop_ev = threading.Event()
                    try:
                        self._send_sse(
                            liveSessionsApi.iter_live_session_stream(
                                raw_path,
                                since_line=since_l,
                                since_cursor=raw_cursor,
                                camera_safe=camera_safe,
                                stop_event=stop_ev,
                                max_events=max_events,
                            )
                        )
                    finally:
                        stop_ev.set()
                    return
                if path == "/api/skydive/status":
                    account = _first_param(qs, "account") or None
                    window = _first_param(qs, "window", "all")
                    try:
                        self._send_json(skydive_svc.get_status(account=account, window=window))
                    except ValueError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                if path == "/api/skydive/tasks":
                    try:
                        start_raw = _first_param(qs, "startTs")
                        end_raw = _first_param(qs, "endTs")
                        res = skydive_svc.list_tasks(
                            account=_first_param(qs, "account") or None,
                            filter_mode=_first_param(qs, "filter", "all"),
                            tone=_first_param(qs, "tone", ""),
                            q=_first_param(qs, "q", ""),
                            start_ts=float(start_raw) if start_raw else None,
                            end_ts=float(end_raw) if end_raw else None,
                            limit=_int_param(qs, "limit", 100, 1, 500),
                            offset=_int_param(qs, "offset", 0, 0, 100000),
                        )
                        self._send_json(res)
                    except ValueError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                if path == "/api/skydive/history":
                    try:
                        res = skydive_svc.list_history(
                            account=_first_param(qs, "account") or None,
                            task_id=_opt_int(qs, "taskId"),
                            unlinked=_first_param(qs, "unlinked") in ("1", "true"),
                            kind=_first_param(qs, "kind") or None,
                            order=_first_param(qs, "order") or None,
                            tail=_first_param(qs, "tail") in ("1", "true"),
                            limit=_int_param(qs, "limit", 150, 1, 500),
                            offset=_int_param(qs, "offset", 0, 0, 100000),
                        )
                        self._send_json(res)
                    except ValueError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                if path == "/api/skydive/record":
                    rk = _first_param(qs, "kind")
                    rid = _first_param(qs, "id")
                    if not rk or not rid:
                        self._send_json({"ok": False, "error": "kind and id are required"}, status=400)
                        return
                    try:
                        res = skydive_svc.get_record_detail(
                            record_kind=rk,
                            record_id=rid,
                            account=_first_param(qs, "account") or None,
                        )
                        self._send_json(res)
                    except FileNotFoundError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, status=404)
                    except ValueError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                if path == "/api/skydive/exposure":
                    earliest_ts: float | None = None
                    try:
                        acc_id, db_p, _ = skydive_svc._resolve_account_db(_first_param(qs, "account") or None)
                        if acc_id and db_p:
                            earliest_ts = skydive_svc._load_db_snapshot(acc_id, db_p)["summary"].get("earliestTaskCreated")
                    except ValueError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                        return
                    except Exception:
                        earliest_ts = None
                    self._send_json(skydive_svc.get_exposure(earliest_skydive_task_ts=earliest_ts))
                    return
                if path == "/api/skydive/stream":
                    account = _first_param(qs, "account") or None
                    max_events = _opt_int(qs, "maxEvents")
                    conn_stop = _ConnectionStopEvent(stop_event, getattr(self, "connection", None))
                    chunks = skydive_svc.iter_sse_updates(
                        account=account,
                        shutdown_event=conn_stop,  # type: ignore[arg-type]
                        max_events=max_events,
                    )
                    self._send_sse(chunks, on_close=conn_stop.set)
                    return
                if path == "/api/watcher/return-digest":
                    camera_safe = _first_param(qs, "cameraSafe").lower() in ("1", "true", "yes")
                    term_disc = live.get_terminal_adapters(
                        {"cameraSafe": ["1" if camera_safe else "0"], "refresh": ["0"]}
                    )
                    roots_payload = tapi.list_teamups({"refresh": ["0"]})
                    sess_payload = liveSessionsApi.list_live_sessions(
                        window_minutes=240,
                        camera_safe=camera_safe,
                        terminal_discovery=term_disc,
                        teamup_roots=roots_payload.get("items") or [],
                    )
                    res = liveSessionsApi.build_return_digest(
                        sessions_payload=sess_payload,
                        camera_safe=camera_safe,
                    )
                    self._send_json(res)
                    return
                if path == "/api/notes/export":
                    raw = engine.export_notes_jsonl().encode("utf-8")
                    self._send_bytes(
                        raw,
                        "application/x-ndjson; charset=utf-8",
                        extra_headers={"Content-Disposition": 'attachment; filename="inspectorNotes.jsonl"'},
                    )
                    return
                if path == "/api/overrides/export":
                    raw = engine.export_overrides_jsonl().encode("utf-8")
                    self._send_bytes(
                        raw,
                        "application/x-ndjson; charset=utf-8",
                        extra_headers={"Content-Disposition": 'attachment; filename="tenfourCorpusOverrides.jsonl"'},
                    )
                    return

                # Reject unknown /api/* routes with explicit 404 JSON rather than SPA index.html
                if path == "/api" or path.startswith("/api/"):
                    self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
                    return

                # Serve built frontend static files (SPA fallback only for browser navigation routes)
                if not dist_dir.exists():
                    self._send_json(
                        {"error": "Frontend bundle not built yet"},
                        status=503,
                    )
                    return

                dist_root = dist_dir.resolve()
                raw_rel = path.lstrip("/")
                decoded_rel = unquote(raw_rel)
                raw_parts = [seg for seg in raw_rel.replace("\\", "/").split("/") if seg]
                decoded_parts = [seg for seg in decoded_rel.replace("\\", "/").split("/") if seg]
                if (
                    "\x00" in raw_rel
                    or "\x00" in decoded_rel
                    or "\\" in raw_rel
                    or "\\" in decoded_rel
                    or ".." in raw_parts
                    or ".." in decoded_parts
                ):
                    self._send_json({"ok": False, "error": "Forbidden path"}, status=403)
                    return
                rel = decoded_rel or "index.html"
                target = (dist_root / rel).resolve()
                is_inside = target.is_relative_to(dist_root)
                if not is_inside:
                    self._send_json({"ok": False, "error": "Forbidden path"}, status=403)
                    return
                if not target.is_file():
                    if rel.startswith(("assets/", "brand/", "fonts/")) or "." in Path(rel).name:
                        self._send_json({"ok": False, "error": "Asset not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    target = dist_root / "index.html"
                ext = target.suffix.lower()
                if ext == ".otf":
                    ctype = "font/otf"
                elif ext == ".woff2":
                    ctype = "font/woff2"
                elif ext == ".svg":
                    ctype = "image/svg+xml"
                else:
                    ctype, _ = mimetypes.guess_type(str(target))
                    if not ctype:
                        ctype = "application/octet-stream"
                if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                    ctype += "; charset=utf-8"
                extra = {"Cache-Control": "public, max-age=3600"} if ext in (".otf", ".woff2", ".png", ".svg") else None
                raw_file = target.read_bytes()
                if target.name == "index.html":
                    meta_tag = f'<meta name="tf-action-token" content="{action_token}" />'
                    html_str = raw_file.decode("utf-8", errors="replace")
                    if "</head>" in html_str:
                        html_str = html_str.replace("</head>", f"  {meta_tag}\n</head>", 1)
                    else:
                        html_str = meta_tag + "\n" + html_str
                    raw_file = html_str.encode("utf-8")
                self._send_bytes(raw_file, ctype, extra_headers=extra)
            except liveTeamupApi.ApiValidationError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            except Exception:
                self._send_json({"error": "Internal server error"}, status=500)

        def do_POST(self) -> None:
            loop_ok, loop_err = liveTeamupApi.validate_loopback_request(self.headers)
            if not loop_ok:
                self._send_json({"ok": False, "error": loop_err}, status=403, close_connection=True)
                return

            parsed = urlparse(self.path)
            if parsed.path in PHASE2_POST_PATHS:
                hdr_ok, hdr_err = liveTeamupApi.require_action_header(
                    self.headers, expected_token=action_token
                )
                if not hdr_ok:
                    self._send_json({"ok": False, "error": hdr_err}, status=403, close_connection=True)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length < 0:
                        self._send_json(
                            {"ok": False, "error": "Invalid Content-Length"},
                            status=400,
                            close_connection=True,
                        )
                        return
                    if length > 500_000:
                        self._send_json(
                            {"ok": False, "error": "Payload too large"},
                            status=413,
                            close_connection=True,
                        )
                        return
                    if length == 0:
                        payload: Any = {}
                    else:
                        payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(payload, dict):
                        self._send_json(
                            {"ok": False, "error": "JSON object payload required"},
                            status=400,
                            close_connection=True,
                        )
                        return
                    if parsed.path == "/api/teamup/launch":
                        res = live.post_launch(payload)
                    elif parsed.path == "/api/teamup/stop":
                        res = live.post_stop(payload)
                    elif parsed.path == "/api/teamup/anchor":
                        res = live.post_anchor(payload)
                    elif parsed.path == "/api/teamup/steer":
                        res = live.post_steer(payload)
                    elif parsed.path == "/api/teamup/since-last-visit/ack":
                        res = live.post_since_last_visit_ack(payload)
                    elif parsed.path == "/api/teamup/decision-card/act":
                        res = live.post_decision_card_action(payload)
                    elif parsed.path == "/api/passthrough/toggle":
                        res = live.post_passthrough_toggle(payload)
                    elif parsed.path == "/api/context-mode/toggle":
                        res = live.post_context_mode_toggle(payload)
                    elif parsed.path == "/api/studio/adjudicate":
                        try:
                            res = studio.adjudicate_item(
                                item_id=str(payload.get("itemId") or ""),
                                source_event_id=str(payload.get("sourceEventId") or payload.get("itemId") or ""),
                                bucket=str(payload.get("bucket") or ""),
                                adjudication_status=str(payload.get("adjudicationStatus") or "approved"),
                                product=str(payload.get("product") or ""),
                                prompt_preview=str(payload.get("promptPreview") or ""),
                                promotion_text=str(payload.get("promotionText") or ""),
                                data_class=str(payload.get("dataClass") or "localOnly"),
                                valid_until_utc=payload.get("validUntilUtc"),
                                rationale=str(payload.get("rationale") or ""),
                                decision3a_blocked=bool(payload.get("decision3ABlocked", False)),
                                actor=str(payload.get("actor") or "owner"),
                                request_id=str(payload.get("requestId") or ""),
                                label_grade=payload.get("labelGrade") or None,
                                heard_event_ids=payload.get("heardEventIds") if isinstance(payload.get("heardEventIds"), list) else None,
                                allow_threat_override=bool(payload.get("allowThreatOverride", False)),
                            )
                        except ValueError as exc:
                            raise liveTeamupApi.ApiValidationError(str(exc)) from exc
                    elif parsed.path == "/api/studio/pair/grade":
                        try:
                            res = studio.grade_training_pair(
                                pair_id=str(payload.get("pairId") or ""),
                                pair_kind=str(payload.get("pairKind") or "dpo"),
                                product=str(payload.get("product") or ""),
                                session_id=str(payload.get("sessionId") or ""),
                                seq=int(payload.get("seq") or 0),
                                verdict=str(payload.get("verdict") or ""),
                                failure_mode=str(payload.get("failureMode") or ""),
                                note=str(payload.get("note") or ""),
                                prompt_preview=str(payload.get("promptPreview") or ""),
                                promotion_text=str(payload.get("promotionText") or ""),
                                decision3a_blocked=bool(payload.get("decision3ABlocked", False)),
                                data_class=str(payload.get("dataClass") or "localOnly"),
                                actor=str(payload.get("actor") or "owner"),
                                request_id=str(payload.get("requestId") or ""),
                                label_grade=payload.get("labelGrade") or None,
                                heard_event_ids=payload.get("heardEventIds") if isinstance(payload.get("heardEventIds"), list) else None,
                                relations=payload.get("relations") if isinstance(payload.get("relations"), list) else None,
                                allow_threat_override=bool(payload.get("allowThreatOverride", False)),
                            )
                        except ValueError as exc:
                            raise liveTeamupApi.ApiValidationError(str(exc)) from exc
                    elif parsed.path == "/api/studio/replay":
                        res = studio.replay_correction(
                            item_id=payload.get("itemId") or None,
                            custom_prompt=payload.get("customPrompt") or None,
                            system_prompt=payload.get("systemPrompt") or None,
                            reveal_outcome=bool(payload.get("revealOutcome", False)),
                            cloud_safe_only=bool(payload.get("cloudSafeOnly", False)),
                        )
                    elif parsed.path == "/api/studio/replay/checkpoint":
                        try:
                            res = studio.run_checkpoint_replay(
                                checkpoint_id=str(payload.get("checkpointId") or "local-checkpoint"),
                                endpoint_url=str(payload.get("endpointUrl") or "http://127.0.0.1:11434/api/chat"),
                                model_name=str(payload.get("modelName") or payload.get("checkpointId") or ""),
                                source_kind=str(payload.get("sourceKind") or "auto"),
                                limit=int(payload.get("limit") or 5),
                                dry_run=bool(payload.get("dryRun", False)),
                                timeout=float(payload.get("timeout") or 45.0),
                                num_ctx=int(payload["numCtx"]) if payload.get("numCtx") else None,
                                explicit_cases=payload.get("cases") if isinstance(payload.get("cases"), list) else None,
                            )
                        except ValueError as exc:
                            raise liveTeamupApi.ApiValidationError(str(exc)) from exc
                    elif parsed.path == "/api/studio/versions/promote":
                        res = studio.store.promote_version(str(payload.get("versionId") or ""))
                    elif parsed.path == "/api/studio/versions/rollback":
                        res = studio.store.rollback_version()
                    elif parsed.path == "/api/studio/adapters/normalize":
                        run_id = str(payload.get("runId") or "").strip()
                        if not run_id or "/" in run_id or ".." in run_id:
                            raise liveTeamupApi.ApiValidationError("Valid runId is required")
                        runs_root = (studio.covenant_dir / "runs").resolve()
                        src_dir = (runs_root / run_id).resolve()
                        if not src_dir.is_relative_to(runs_root):
                            raise liveTeamupApi.ApiValidationError("Invalid runId path")
                        dst_dir = studio.benchmark_dir / "adapters" / f"{run_id}_mlx"
                        res = studioEngine.normalize_adapter_for_mlx_lm(src_dir, dst_dir)
                    elif parsed.path == "/api/studio/rlvr/package":
                        raw_max = payload.get("maxRowsPerSplit")
                        max_rows = int(raw_max) if isinstance(raw_max, int) and raw_max > 0 else None
                        res = rlvr.create_clean_package(max_rows_per_split=max_rows)
                    elif parsed.path == "/api/studio/rlvr/stage":
                        res = rlvr.stage_rlvr_run(
                            contract_input=payload.get("contract") or payload,
                            package_id=payload.get("packageId") or None,
                            verify_and_consume_now=bool(payload.get("verifyAndConsume", False)),
                        )
                    elif parsed.path == "/api/studio/workbench/task/save":
                        res = workbench.save_task(payload)
                    elif parsed.path == "/api/studio/workbench/task/revert":
                        res = workbench.revert_task(task_key=str(payload.get("taskKey") or ""))
                    elif parsed.path == "/api/studio/workbench/task/verify":
                        res = workbench.verify_task(payload)
                    elif parsed.path == "/api/watcher/draft":
                        res = liveSessionsApi.record_transient_draft(
                            workspace_path=str(payload.get("workspacePath") or ""),
                            artifact_key=str(payload.get("artifactKey") or ""),
                            content_text=str(payload.get("contentText") or ""),
                        )
                    elif parsed.path == "/api/live/session/send":
                        res = liveSessionsApi.send_live_session_prompt(
                            adapter=str(payload.get("adapter") or ""),
                            pane_id=str(payload.get("paneId") or ""),
                            text=str(payload.get("text") or ""),
                        )
                    elif parsed.path == "/api/live/session/interrupt":
                        res = liveSessionsApi.interrupt_live_session(
                            adapter=str(payload.get("adapter") or ""),
                            pane_id=str(payload.get("paneId") or ""),
                        )
                    elif parsed.path == "/api/live/chat/start":
                        raw_fast = payload.get("fastMode")
                        fast_mode = raw_fast if isinstance(raw_fast, bool) else None
                        res = liveSessionsApi.start_live_chat(
                            provider=str(payload.get("provider") or ""),
                            objective=str(payload.get("objective") or ""),
                            repo_path=str(payload.get("repoPath") or ""),
                            model=str(payload.get("requestedModel") or payload.get("model") or ""),
                            effort=str(payload.get("effort") or ""),
                            fast_mode=fast_mode,
                        )
                    elif parsed.path == "/api/skydive/control":
                        try:
                            res = skydive_svc.control_app(
                                action=str(payload.get("action") or ""),
                                force=bool(payload.get("force", False)),
                            )
                        except ValueError as exc:
                            raise liveTeamupApi.ApiValidationError(str(exc)) from exc
                    elif parsed.path == "/api/skydive/approvals":
                        try:
                            if "approved" not in payload or not isinstance(payload.get("approved"), bool):
                                raise ValueError("approved boolean is required")
                            res = skydive_svc.set_app_approval(
                                bundle_id=str(payload.get("bundleId") or ""),
                                approved=bool(payload["approved"]),
                            )
                        except ValueError as exc:
                            raise liveTeamupApi.ApiValidationError(str(exc)) from exc
                    elif parsed.path == "/api/skydive/messages-policy":
                        try:
                            read_v = payload.get("readAllowAll")
                            send_v = payload.get("sendAllowAll")
                            res = skydive_svc.set_messages_policy(
                                read_allow_all=bool(read_v) if isinstance(read_v, bool) else None,
                                send_allow_all=bool(send_v) if isinstance(send_v, bool) else None,
                            )
                        except ValueError as exc:
                            raise liveTeamupApi.ApiValidationError(str(exc)) from exc
                    elif parsed.path == "/api/skydive/observation-blocklist":
                        try:
                            if "blocked" not in payload or not isinstance(payload.get("blocked"), bool):
                                raise ValueError("blocked boolean is required")
                            res = skydive_svc.set_observation_block(
                                bundle_id=str(payload.get("bundleId") or ""),
                                blocked=bool(payload["blocked"]),
                            )
                        except ValueError as exc:
                            raise liveTeamupApi.ApiValidationError(str(exc)) from exc
                    elif parsed.path == "/api/skydive/preferences":
                        try:
                            res = skydive_svc.set_preferences(
                                launcher_input=str(payload["launcherInput"]) if payload.get("launcherInput") is not None else None,
                                cursor_speed=str(payload["cursorSpeed"]) if payload.get("cursorSpeed") is not None else None,
                            )
                        except ValueError as exc:
                            raise liveTeamupApi.ApiValidationError(str(exc)) from exc
                    elif parsed.path == "/api/skydive/backup-now":
                        res = skydive_svc.run_backup_now()
                    else:
                        res = live.post_terminal_popout(payload)
                    self._send_json(res, status=self._http_status(res))
                except liveTeamupApi.ApiValidationError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
                except Exception as exc:
                    self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=400)
                return

            if parsed.path not in ("/api/notes", "/api/notes/batch", "/api/notes/batch/restore"):
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
                return
            hdr_ok, hdr_err = liveTeamupApi.require_action_header(
                self.headers, expected_token=action_token
            )
            if not hdr_ok:
                self._send_json({"ok": False, "error": hdr_err}, status=403, close_connection=True)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                max_len = 200_000 if parsed.path == "/api/notes" else 5_000_000
                if length <= 0:
                    self._send_json({"error": "Invalid Content-Length"}, status=400, close_connection=True)
                    return
                if length > max_len:
                    self._send_json({"error": "Payload too large"}, status=413, close_connection=True)
                    return
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    self._send_json({"error": "JSON object payload required"}, status=400, close_connection=True)
                    return

                if parsed.path == "/api/notes":
                    target_type = str(payload.get("targetType") or "")
                    target_id = str(payload.get("targetId") or "")
                    prev_state = engine.notes.get_one(target_type, target_id) if target_type and target_id else None
                    merge = bool(payload.get("merge", False))
                    saved = engine.notes.upsert(
                        target_type=target_type,
                        target_id=target_id,
                        verdict=str(payload["verdict"]) if "verdict" in payload else None,
                        tags=list(payload["tags"]) if "tags" in payload else None,
                        note=str(payload["note"]) if "note" in payload else None,
                        author_override=str(payload["authorOverride"]) if "authorOverride" in payload else None,
                        sft_status=str(payload["sftStatus"]) if "sftStatus" in payload else None,
                        eval_status=str(payload["evalStatus"]) if "evalStatus" in payload else None,
                        rule_bug=bool(payload["ruleBug"]) if "ruleBug" in payload else None,
                        merge=merge,
                    )
                    self._send_json(
                        {
                            "ok": True,
                            "note": saved,
                            "previousState": prev_state,
                            "notesSummary": engine._notes_summary(),
                        }
                    )
                    return

                if parsed.path == "/api/notes/batch":
                    target_type = str(payload.get("targetType") or "event")
                    apply_to_filter = bool(payload.get("applyToFilter", False))
                    truncated = False
                    if apply_to_filter:
                        if target_type != "event":
                            raise ValueError("applyToFilter currently supports targetType='event'")
                        filter_mode = str(payload.get("filterMode") or "messages")
                        filter_query = payload.get("filterQuery") or {}
                        max_items = int(payload.get("maxItems", 5000))
                        resolved = engine.resolve_matching_ids(filter_mode, filter_query, max_items=max_items)
                        target_ids = resolved["ids"]
                        total_matched = int(resolved["total"])
                        truncated = bool(resolved["truncated"])
                        if not target_ids:
                            self._send_json(
                                {
                                    "ok": True,
                                    "updatedCount": 0,
                                    "totalMatched": 0,
                                    "truncated": False,
                                    "affectedIds": [],
                                    "notesById": {},
                                    "previousStates": {},
                                    "notesSummary": engine._notes_summary(),
                                }
                            )
                            return
                    else:
                        target_ids = list(payload.get("targetIds") or [])
                        total_matched = len(target_ids)

                    merge = bool(payload.get("merge", True))
                    clear = bool(payload.get("clear", False))
                    res = engine.notes.batch_upsert(
                        target_type=target_type,
                        target_ids=target_ids,
                        verdict=str(payload["verdict"]) if "verdict" in payload else None,
                        tags=list(payload["tags"]) if "tags" in payload else None,
                        note=str(payload["note"]) if "note" in payload else None,
                        author_override=str(payload["authorOverride"]) if "authorOverride" in payload else None,
                        sft_status=str(payload["sftStatus"]) if "sftStatus" in payload else None,
                        eval_status=str(payload["evalStatus"]) if "evalStatus" in payload else None,
                        rule_bug=bool(payload["ruleBug"]) if "ruleBug" in payload else None,
                        merge=merge,
                        clear=clear,
                    )
                    self._send_json(
                        {
                            "ok": True,
                            "updatedCount": res["updatedCount"],
                            "totalMatched": total_matched,
                            "truncated": truncated,
                            "affectedIds": res["affectedIds"],
                            "notesById": res["notesById"],
                            "previousStates": res["previousStates"],
                            "notesSummary": engine._notes_summary(),
                        }
                    )
                    return

                # /api/notes/batch/restore
                target_type = str(payload.get("targetType") or "event")
                prev_states = payload.get("previousStates") or {}
                restored = engine.notes.batch_restore(target_type=target_type, previous_states=prev_states)
                self._send_json(
                    {
                        "ok": True,
                        "restoredCount": restored["restoredCount"],
                        "restoredNotes": restored["restoredNotes"],
                        "notesSummary": engine._notes_summary(),
                    }
                )
            except Exception as exc:
                self._send_json({"error": f"{type(exc).__name__}: {exc}"}, status=400)

    return InspectorHandler


class InsightsHTTPServer(ThreadingHTTPServer):
    """Loopback ThreadingHTTPServer with larger listen backlog and clean daemon worker threads."""

    request_queue_size = 64
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    parser = argparse.ArgumentParser(description="TF Insights local web server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8420)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--labels-dir", type=Path, default=DEFAULT_LABELS_DIR)
    parser.add_argument("--benchmark-dir", type=Path, default=DEFAULT_BENCHMARK_DIR)
    parser.add_argument("--notes-db", type=Path, default=DEFAULT_NOTES_DB)
    parser.add_argument("--dist-dir", type=Path, default=DEFAULT_DIST_DIR)
    parser.add_argument(
        "--no-auto-passthrough",
        action="store_true",
        help="Do not auto-start the 127.0.0.1 Tier 1 pass-through logger at server boot.",
    )
    args = parser.parse_args()
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit(f"Refusing to bind TF Insights outside local loopback: {args.host}")

    t0 = time.perf_counter()
    engine = CorpusEngine(
        db_path=args.db,
        labels_dir=args.labels_dir,
        benchmark_dir=args.benchmark_dir,
        notes_db=args.notes_db,
    )
    meta = engine.get_meta()

    teamup_service = teamupApi.TeamupApiService()
    live_controller = liveTeamupApi.LiveTeamupController(teamup_service=teamup_service)
    if not args.no_auto_passthrough:
        try:
            pt_boot = live_controller.post_passthrough_toggle({"enabled": True})
            if pt_boot.get("running"):
                print(
                    f"Tier 1 pass-through ready at {pt_boot.get('baseUrl')} "
                    f"(journal: {pt_boot.get('journalPath')})",
                    flush=True,
                )
        except Exception as exc:
            print(f"Tier 1 pass-through boot warning: {exc}", flush=True)
    threading.Thread(
        target=live_controller.reconcile_active_boards,
        name="tf-boot-reconcile",
        daemon=True,
    ).start()
    observability_service = observabilityEngine.ObservabilityService(
        corpus_engine=engine,
        teamup_service=teamup_service,
    )
    studio_service = studioEngine.StudioService(corpus_engine=engine)
    rlvr_service = rlvrEngine.RlvrService()
    workbench_service = taskWorkbench.TaskWorkbenchEngine()
    skydive_service = skydiveApi.SkydiveMonitorService(
        passthrough_status_fn=live_controller.get_passthrough_status,
    )
    shutdown_event = threading.Event()
    if engine.warehouse_ready:
        threading.Thread(
            target=observability_service.get_snapshot,
            kwargs={"days": 14},
            name="tf-observability-warmup",
            daemon=True,
        ).start()
    server = InsightsHTTPServer(
        (args.host, args.port),
        make_handler(
            engine,
            args.dist_dir,
            teamup_service=teamup_service,
            live_controller=live_controller,
            observability_service=observability_service,
            studio_service=studio_service,
            rlvr_service=rlvr_service,
            workbench_service=workbench_service,
            skydive_service=skydive_service,
            shutdown_event=shutdown_event,
        ),
    )
    print(
        f"TF Insights ready at http://{args.host}:{args.port} "
        f"(warmed in {(time.perf_counter() - t0):.2f}s | "
        f"warehouse={'ready' if engine.warehouse_ready else 'empty'} | "
        f"{meta['counts']['events']:,} events, {meta['counts']['sessions']:,} sessions, "
        f"{meta['counts']['labeledEvents']:,} labeled, {meta['counts']['benchmarkRows']:,} benchmarkV1)",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutdown_event.set()
        live_controller.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
