"""Phase 4 Observability, Attention, Cost Intelligence, and Reasoning-Summary Coverage Watchdog.

Reads strictly read-only from live local stores:
- ~/data/aiCorpus/live/telemetry.sqlite (copied via sqlite3.Connection.backup into :memory:)
- ~/.codex/sessions/, ~/.codex/config.toml, ~/.codex/models_cache.json
- ~/.claude/projects/, ~/.gemini/antigravity-cli/brain/
- ~/data/aiCorpus/lake/raw/*/manifest.json (latest sealed dailyCapture snapshot)
- ~/data/aiCorpus/curated/modelIntegrityLedger.jsonl
- DuckDB warehouse (`CorpusEngine`) and `TeamupApiService` deduped billing ledger

Zero synthetic demo data. All interval math subtracts exact union-merged idle intervals
from focus spans and deduplicates overlapping agent wait periods.
"""

from __future__ import annotations

import collections
import glob
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ANALYTICS_DIR = Path(__file__).resolve().parent
V2_ROOT = ANALYTICS_DIR.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

HOME = Path.home()
DEFAULT_TELEMETRY_DB = HOME / "data" / "aiCorpus" / "live" / "telemetry.sqlite"
DEFAULT_CODEX_SESSIONS_DIR = HOME / ".codex" / "sessions"
DEFAULT_CODEX_CONFIG = HOME / ".codex" / "config.toml"
DEFAULT_CODEX_MODELS_CACHE = HOME / ".codex" / "models_cache.json"
DEFAULT_CLAUDE_PROJECTS_DIR = HOME / ".claude" / "projects"
DEFAULT_AGY_BRAIN_DIR = HOME / ".gemini" / "antigravity-cli" / "brain"
DEFAULT_LAKE_RAW_DIR = HOME / "data" / "aiCorpus" / "lake" / "raw"
DEFAULT_LEDGER_PATH = HOME / "data" / "aiCorpus" / "curated" / "modelIntegrityLedger.jsonl"
DEFAULT_PASSTHROUGH_DIR = HOME / "data" / "aiCorpus" / "live" / "passthrough"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def percentile(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(math.ceil((p / 100.0) * len(s))) - 1))
    return round(float(s[idx]), 2)


def merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Merge overlapping [start, end] epoch intervals cleanly in O(n log n)."""
    valid = sorted((a, b) for a, b in intervals if b > a)
    if not valid:
        return []
    merged: list[tuple[float, float]] = [valid[0]]
    for start, end in valid[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            if end > prev_e:
                merged[-1] = (prev_s, end)
        else:
            merged.append((start, end))
    return merged


def subtract_intervals(
    focus_start: float,
    focus_end: float,
    merged_idle: list[tuple[float, float]],
) -> tuple[float, float]:
    """Return (attended_seconds, idle_overlap_seconds) for one focus interval against merged idle ranges."""
    if focus_end <= focus_start:
        return 0.0, 0.0
    total = focus_end - focus_start
    overlap = 0.0
    # Binary search / linear sweep over sorted merged_idle
    lo, hi = 0, len(merged_idle)
    while lo < hi:
        mid = (lo + hi) // 2
        if merged_idle[mid][1] <= focus_start:
            lo = mid + 1
        else:
            hi = mid
    i = lo
    while i < len(merged_idle):
        is_, ie = merged_idle[i]
        if is_ >= focus_end:
            break
        ov_s = max(focus_start, is_)
        ov_e = min(focus_end, ie)
        if ov_e > ov_s:
            overlap += ov_e - ov_s
        i += 1
    return max(0.0, total - overlap), overlap


def _backup_sqlite_ro(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    try:
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.OperationalError:
        try:
            src = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True, timeout=5.0)
        except sqlite3.OperationalError:
            return None
    mem = sqlite3.connect(":memory:")
    try:
        src.backup(mem)
    finally:
        src.close()
    mem.row_factory = sqlite3.Row
    return mem


def compute_telemetry_attention(
    telemetry_db: Path = DEFAULT_TELEMETRY_DB,
    *,
    days: int = 14,
) -> dict[str, Any]:
    """Compute exact idle-subtracted attended focus, switches, voice dictation, and shell health."""
    mem = _backup_sqlite_ro(telemetry_db)
    if mem is None:
        return {
            "available": False,
            "dbPath": str(telemetry_db),
            "windowDays": days,
            "attendedFocusHours": 0.0,
            "rawFocusHours": 0.0,
            "idleOverlapHours": 0.0,
            "contextSwitches": 0,
            "switchesPerAttendedHour": 0.0,
            "attentionHygiene": {
                "deepWorkSharePct": 0.0,
                "longestFocusBlockMin": 0.0,
                "medianFocusBlockMin": 0.0,
                "blocks15mPlus": 0,
                "totalFocusBlocks": 0,
            },
            "topApps": [],
            "dailyFocus": [],
            "voice": {"totalEvents": 0, "okRatePct": None, "nullDurationCount": 0},
            "shell": {"totalEvents": 0, "failureRatePct": None, "topBranches": []},
            "watcherMeta": {},
        }

    try:
        now = _utc_now()
        cutoff = now - timedelta(days=max(1, int(days)))
        cutoff_epoch = cutoff.timestamp()

        idle_raw: list[tuple[float, float]] = []
        for r in mem.execute("SELECT started_at_utc, ended_at_utc FROM idle_intervals").fetchall():
            ds = parse_iso_utc(r["started_at_utc"])
            de = parse_iso_utc(r["ended_at_utc"])
            if ds and de and de.timestamp() > cutoff_epoch:
                idle_raw.append((ds.timestamp(), de.timestamp()))
        merged_idle = merge_intervals(idle_raw)

        raw_focus_s = 0.0
        attended_focus_s = 0.0
        idle_overlap_s = 0.0
        app_attended_s: collections.Counter[str] = collections.Counter()
        daily_attended_s: collections.Counter[str] = collections.Counter()
        daily_switches: collections.Counter[str] = collections.Counter()
        total_switches = 0
        earliest_ts: str | None = None
        latest_ts: str | None = None
        attended_spans: list[tuple[float, float]] = []

        focus_rows = mem.execute(
            "SELECT app_name, app_bundle_id, started_at_utc, ended_at_utc, duration_ms, is_locked "
            "FROM focus_intervals ORDER BY started_at_utc ASC"
        ).fetchall()
        for r in focus_rows:
            if int(r["is_locked"] or 0) != 0:
                continue
            ds = parse_iso_utc(r["started_at_utc"])
            de = parse_iso_utc(r["ended_at_utc"])
            if not ds or not de or de.timestamp() <= cutoff_epoch:
                continue
            s_ep = max(ds.timestamp(), cutoff_epoch)
            e_ep = de.timestamp()
            if e_ep <= s_ep:
                continue
            if earliest_ts is None:
                earliest_ts = r["started_at_utc"]
            latest_ts = r["ended_at_utc"]
            raw_dur = e_ep - s_ep
            att_s, ov_s = subtract_intervals(s_ep, e_ep, merged_idle)
            raw_focus_s += raw_dur
            attended_focus_s += att_s
            idle_overlap_s += ov_s
            if att_s >= 5.0 and ov_s < raw_dur * 0.5:
                attended_spans.append((s_ep, s_ep + att_s))
            app_label = str(r["app_name"] or r["app_bundle_id"] or "Unknown")
            app_attended_s[app_label] += att_s
            # Split intervals crossing UTC midnight so attended focus and idle overlap attribute to each UTC day
            cur_ep = s_ep
            first_seg = True
            while cur_ep < e_ep:
                cur_dt = datetime.fromtimestamp(cur_ep, tz=timezone.utc)
                next_mid = (cur_dt.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()
                seg_e = min(e_ep, next_mid)
                seg_att, _ = subtract_intervals(cur_ep, seg_e, merged_idle)
                seg_day = cur_dt.strftime("%Y-%m-%d")
                daily_attended_s[seg_day] += seg_att
                if first_seg:
                    daily_switches[seg_day] += 1
                    first_seg = False
                cur_ep = seg_e
            total_switches += 1

        # Group contiguous attended spans (gaps <= 90s) into unbroken focus sessions for attention hygiene
        focus_block_mins: list[float] = []
        if attended_spans:
            attended_spans.sort()
            blk_s, blk_e = attended_spans[0]
            for s_ep, e_ep in attended_spans[1:]:
                if s_ep - blk_e <= 90.0:
                    if e_ep > blk_e:
                        blk_e = e_ep
                else:
                    focus_block_mins.append((blk_e - blk_s) / 60.0)
                    blk_s, blk_e = s_ep, e_ep
            focus_block_mins.append((blk_e - blk_s) / 60.0)
        deep_mins = sum(m for m in focus_block_mins if m >= 15.0)
        total_blk_mins = sum(focus_block_mins)
        deep_work_share = round((deep_mins / total_blk_mins) * 100.0, 1) if total_blk_mins > 0 else 0.0
        longest_blk_min = round(max(focus_block_mins), 1) if focus_block_mins else 0.0
        median_blk_min = percentile(focus_block_mins, 50) or 0.0
        blocks_15m_plus = sum(1 for m in focus_block_mins if m >= 15.0)

        attended_hours = round(attended_focus_s / 3600.0, 2)
        raw_hours = round(raw_focus_s / 3600.0, 2)
        idle_overlap_hours = round(idle_overlap_s / 3600.0, 2)
        switches_per_hr = round(total_switches / attended_hours, 1) if attended_hours > 0.05 else 0.0

        top_apps = [
            {
                "app": app,
                "attendedMinutes": round(sec / 60.0, 1),
                "sharePct": round((sec / attended_focus_s) * 100.0, 1) if attended_focus_s > 0 else 0.0,
            }
            for app, sec in app_attended_s.most_common(8)
        ]

        daily_focus = [
            {
                "day": day,
                "attendedHours": round(daily_attended_s[day] / 3600.0, 2),
                "switches": int(daily_switches[day]),
            }
            for day in sorted(daily_attended_s.keys())
        ]

        # Voice dictation metrics
        v_rows = mem.execute(
            "SELECT ts_utc, source, status, audio_seconds, inference_seconds, total_seconds, text_chars "
            "FROM voice_events"
        ).fetchall()
        v_total = 0
        v_ok = 0
        v_null_dur = 0
        v_audio_s = 0.0
        v_chars = 0
        v_infer_vals: list[float] = []
        for r in v_rows:
            dt = parse_iso_utc(r["ts_utc"])
            if dt and dt.timestamp() < cutoff_epoch:
                continue
            v_total += 1
            if str(r["status"] or "").lower() in ("ok", "success", "completed", "transcribed"):
                v_ok += 1
            if r["audio_seconds"] is None or r["total_seconds"] is None:
                v_null_dur += 1
            if isinstance(r["audio_seconds"], (int, float)):
                v_audio_s += float(r["audio_seconds"])
            if isinstance(r["inference_seconds"], (int, float)) and float(r["inference_seconds"]) >= 0:
                v_infer_vals.append(float(r["inference_seconds"]))
            if isinstance(r["text_chars"], int):
                v_chars += int(r["text_chars"])

        # Shell command telemetry
        s_rows = mem.execute(
            "SELECT ts_utc, cwd, git_branch, exit_code, duration_ms FROM shell_events"
        ).fetchall()
        s_total = 0
        s_fail = 0
        s_durs: list[float] = []
        s_branches: collections.Counter[str] = collections.Counter()
        for r in s_rows:
            dt = parse_iso_utc(r["ts_utc"])
            if dt and dt.timestamp() < cutoff_epoch:
                continue
            s_total += 1
            if int(r["exit_code"] or 0) != 0:
                s_fail += 1
            if isinstance(r["duration_ms"], (int, float)):
                s_durs.append(float(r["duration_ms"]))
            br = str(r["git_branch"] or "").strip()
            if br:
                s_branches[br] += 1

        meta_map = {
            str(r["key"]): str(r["value"])
            for r in mem.execute("SELECT key, value FROM watcher_meta").fetchall()
        }

        return {
            "available": True,
            "dbPath": str(telemetry_db),
            "windowDays": days,
            "earliestTsUtc": earliest_ts,
            "latestTsUtc": latest_ts,
            "attendedFocusHours": attended_hours,
            "rawFocusHours": raw_hours,
            "idleOverlapHours": idle_overlap_hours,
            "contextSwitches": total_switches,
            "switchesPerAttendedHour": switches_per_hr,
            "attentionHygiene": {
                "deepWorkSharePct": deep_work_share,
                "longestFocusBlockMin": longest_blk_min,
                "medianFocusBlockMin": median_blk_min,
                "blocks15mPlus": blocks_15m_plus,
                "totalFocusBlocks": len(focus_block_mins),
            },
            "topApps": top_apps,
            "dailyFocus": daily_focus,
            "voice": {
                "totalEvents": v_total,
                "okCount": v_ok,
                "okRatePct": round((v_ok / v_total) * 100.0, 1) if v_total else None,
                "nullDurationCount": v_null_dur,
                "totalAudioMinutes": round(v_audio_s / 60.0, 1),
                "totalTextChars": v_chars,
                "p50InferenceSecs": percentile(v_infer_vals, 50),
                "p90InferenceSecs": percentile(v_infer_vals, 90),
            },
            "shell": {
                "totalEvents": s_total,
                "failureCount": s_fail,
                "failureRatePct": round((s_fail / s_total) * 100.0, 1) if s_total else None,
                "p50DurationMs": percentile(s_durs, 50),
                "p90DurationMs": percentile(s_durs, 90),
                "topBranches": [{"branch": b, "count": c} for b, c in s_branches.most_common(5)],
            },
            "watcherMeta": meta_map,
        }
    finally:
        mem.close()


def _parse_codex_config(config_path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {
        "exists": config_path.is_file(),
        "path": str(config_path),
        "model": None,
        "reasoningEffort": None,
        "reasoningSummary": None,
    }
    if not config_path.is_file():
        return out
    try:
        raw = config_path.read_text(encoding="utf-8", errors="replace")
        parsed = tomllib.loads(raw)
        out["model"] = parsed.get("model")
        out["reasoningEffort"] = parsed.get("model_reasoning_effort")
        out["reasoningSummary"] = parsed.get("model_reasoning_summary")
    except Exception:
        pass
    return out


def _parse_models_cache(cache_path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {
        "exists": cache_path.is_file(),
        "path": str(cache_path),
        "clientVersion": None,
        "fetchedAt": None,
        "mtimeUtc": None,
        "modelsSummaryDrift": [],
    }
    if not cache_path.is_file():
        return out
    try:
        st = cache_path.stat()
        out["mtimeUtc"] = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        doc = json.loads(cache_path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(doc, dict):
            out["clientVersion"] = doc.get("client_version") or doc.get("cli_version")
            out["fetchedAt"] = doc.get("fetched_at") or doc.get("updated_at")
            models = doc.get("models") if isinstance(doc.get("models"), list) else []
            drift: list[dict[str, Any]] = []
            for m in models:
                if not isinstance(m, dict):
                    continue
                slug = str(m.get("slug") or m.get("id") or "")
                default_sum = m.get("default_reasoning_summary")
                supports_sum = m.get("supports_reasoning_summaries")
                if slug and (default_sum == "none" or supports_sum is False or supports_sum is None):
                    if any(tok in slug.lower() for tok in ("astra", "gpt-6", "gpt-5", "codex")):
                        drift.append(
                            {
                                "model": slug,
                                "defaultReasoningSummary": default_sum,
                                "supportsReasoningSummaries": supports_sum,
                            }
                        )
            out["modelsSummaryDrift"] = drift[:12]
            out["modelsSummaryDriftTotal"] = len(drift)
    except Exception:
        pass
    return out


def compute_reasoning_summary_watchdog(
    *,
    codex_sessions_dir: Path = DEFAULT_CODEX_SESSIONS_DIR,
    codex_config_path: Path = DEFAULT_CODEX_CONFIG,
    codex_models_cache_path: Path = DEFAULT_CODEX_MODELS_CACHE,
    days: int = 14,
    file_cache: dict[str, tuple[int, int, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Compute actual daily reasoning-summary presence share per model & CLI version plus models_cache drift."""
    cfg = _parse_codex_config(codex_config_path)
    cache_info = _parse_models_cache(codex_models_cache_path)

    now = _utc_now()
    cutoff_epoch = (now - timedelta(days=max(1, int(days)))).timestamp()

    # Aggregate by (model, cli_version) and by (day, model)
    by_model_cli: dict[tuple[str, str], dict[str, int]] = collections.defaultdict(
        lambda: {"sessions": 0, "reasoningBlocks": 0, "withSummary": 0, "emptySummary": 0, "withEncrypted": 0, "turnCtxNone": 0, "turnCtxTotal": 0}
    )
    by_day_model: dict[tuple[str, str], dict[str, int]] = collections.defaultdict(
        lambda: {"reasoningBlocks": 0, "withSummary": 0, "emptySummary": 0}
    )
    total_sessions_scanned = 0
    total_reasoning_blocks = 0
    total_with_summary = 0
    total_with_encrypted = 0

    if codex_sessions_dir.is_dir():
        for root, _, files in os.walk(codex_sessions_dir):
            for fname in files:
                if not fname.endswith(".jsonl"):
                    continue
                fpath = Path(root) / fname
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                if st.st_mtime < cutoff_epoch:
                    continue
                key = f"v2:{fpath}"
                cached = file_cache.get(key) if file_cache is not None else None
                if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                    summary = cached[2]
                else:
                    summary = _scan_codex_rollout_for_watchdog(fpath)
                    if file_cache is not None:
                        file_cache[key] = (st.st_mtime_ns, st.st_size, summary)

                cli_ver = summary["cliVersion"] or "unknown"
                fallback_day = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
                session_models_seen: set[str] = set()
                in_window_any = False

                for ev in summary["events"]:
                    ev_ep = ev["tsEpoch"]
                    if ev_ep is not None and ev_ep < cutoff_epoch:
                        continue
                    in_window_any = True
                    m_key = ev["model"] or summary["model"] or "unknown"
                    d_key = ev["day"] or fallback_day
                    session_models_seen.add(m_key)
                    agg = by_model_cli[(m_key, cli_ver)]
                    if ev["kind"] == "turn_context":
                        agg["turnCtxTotal"] += 1
                        if ev["summaryNone"]:
                            agg["turnCtxNone"] += 1
                    elif ev["kind"] == "reasoning":
                        agg["reasoningBlocks"] += 1
                        dagg = by_day_model[(d_key, m_key)]
                        dagg["reasoningBlocks"] += 1
                        total_reasoning_blocks += 1
                        if ev["hasSummary"]:
                            agg["withSummary"] += 1
                            dagg["withSummary"] += 1
                            total_with_summary += 1
                        else:
                            agg["emptySummary"] += 1
                            dagg["emptySummary"] += 1
                        if ev["hasEncrypted"]:
                            agg["withEncrypted"] += 1
                            total_with_encrypted += 1

                if in_window_any:
                    total_sessions_scanned += 1
                    for m_key in session_models_seen:
                        by_model_cli[(m_key, cli_ver)]["sessions"] += 1

    model_rows = []
    alerts: list[dict[str, Any]] = []
    for (model_name, cli_ver), counts in sorted(
        by_model_cli.items(),
        key=lambda kv: kv[1]["reasoningBlocks"],
        reverse=True,
    ):
        rb = counts["reasoningBlocks"]
        ws = counts["withSummary"]
        cov = round((ws / rb) * 100.0, 1) if rb > 0 else None
        enc_cov = round((counts["withEncrypted"] / rb) * 100.0, 1) if rb > 0 else None
        row = {
            "model": model_name,
            "cliVersion": cli_ver,
            "sessions": counts["sessions"],
            "reasoningBlocks": rb,
            "withSummary": ws,
            "emptySummary": counts["emptySummary"],
            "summaryCoveragePct": cov,
            "encryptedCoveragePct": enc_cov,
            "turnContextSummaryNoneCount": counts["turnCtxNone"],
            "turnContextTotalCount": counts["turnCtxTotal"],
        }
        model_rows.append(row)
        if cfg.get("reasoningSummary") == "detailed" and rb >= 10 and cov is not None and cov < 10.0:
            alerts.append(
                {
                    "severity": "warning",
                    "code": "codex_reasoning_summary_drop",
                    "model": model_name,
                    "cliVersion": cli_ver,
                    "detail": (
                        f"{model_name} (CLI {cli_ver}) emitted summaries on {ws}/{rb} reasoning blocks "
                        f"({cov}%) while config.toml requests model_reasoning_summary='detailed'."
                    ),
                }
            )

    if cache_info["modelsSummaryDrift"] and cfg.get("reasoningSummary") == "detailed":
        affected = [d["model"] for d in cache_info["modelsSummaryDrift"][:4]]
        alerts.append(
            {
                "severity": "info",
                "code": "models_cache_summary_settings",
                "model": ", ".join(affected),
                "cliVersion": cache_info.get("clientVersion") or "unknown",
                "detail": (
                    f"~/.codex/models_cache.json (writer {cache_info.get('clientVersion') or 'unknown'}) "
                    f"sets default_reasoning_summary='none' or omits supports_reasoning_summaries on {', '.join(affected)}."
                ),
            }
        )

    daily_series = [
        {
            "day": day,
            "model": model_name,
            "reasoningBlocks": c["reasoningBlocks"],
            "withSummary": c["withSummary"],
            "summaryCoveragePct": round((c["withSummary"] / c["reasoningBlocks"]) * 100.0, 1)
            if c["reasoningBlocks"] > 0
            else None,
        }
        for (day, model_name), c in sorted(by_day_model.items())
    ]

    status = "alert" if any(a["severity"] == "warning" for a in alerts) else ("drift" if alerts else "healthy")
    return {
        "status": status,
        "windowDays": days,
        "config": cfg,
        "modelsCache": cache_info,
        "totals": {
            "sessionsScanned": total_sessions_scanned,
            "reasoningBlocks": total_reasoning_blocks,
            "withSummary": total_with_summary,
            "withEncrypted": total_with_encrypted,
            "summaryCoveragePct": round((total_with_summary / total_reasoning_blocks) * 100.0, 1)
            if total_reasoning_blocks > 0
            else None,
            "encryptedRetentionPct": round((total_with_encrypted / total_reasoning_blocks) * 100.0, 1)
            if total_reasoning_blocks > 0
            else None,
        },
        "byModelAndCli": model_rows[:12],
        "modelCliRowsTotal": len(model_rows),
        "dailyCoverage": daily_series,
        "alerts": alerts[:8],
    }


def _scan_codex_rollout_for_watchdog(fpath: Path) -> dict[str, Any]:
    model: str | None = None
    cli_version: str | None = None
    day: str | None = None
    events: list[dict[str, Any]] = []

    try:
        with fpath.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                if (
                    '"reasoning"' not in line
                    and '"turn_context"' not in line
                    and '"session_meta"' not in line
                ):
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                ts_raw = rec.get("timestamp")
                ts_dt = parse_iso_utc(ts_raw) if isinstance(ts_raw, str) else None
                ev_ep = ts_dt.timestamp() if ts_dt else None
                ev_day = ts_dt.strftime("%Y-%m-%d") if ts_dt else (ts_raw[:10] if isinstance(ts_raw, str) and len(ts_raw) >= 10 else None)
                if day is None and ev_day:
                    day = ev_day
                rtype = rec.get("type")
                pl = rec.get("payload")
                if not isinstance(pl, dict):
                    continue
                if rtype == "session_meta":
                    if pl.get("cli_version"):
                        cli_version = str(pl["cli_version"])
                elif rtype == "turn_context":
                    if pl.get("model"):
                        model = str(pl["model"])
                    events.append(
                        {
                            "kind": "turn_context",
                            "tsEpoch": ev_ep,
                            "day": ev_day,
                            "model": model,
                            "summaryNone": str(pl.get("summary") or "").lower() == "none",
                        }
                    )
                elif rtype == "response_item" and pl.get("type") == "reasoning":
                    summ = pl.get("summary") or []
                    has_text = any(
                        isinstance(b, dict) and isinstance(b.get("text"), str) and b["text"].strip()
                        for b in summ
                    )
                    enc = pl.get("encrypted_content")
                    events.append(
                        {
                            "kind": "reasoning",
                            "tsEpoch": ev_ep,
                            "day": ev_day,
                            "model": model,
                            "hasSummary": has_text,
                            "hasEncrypted": isinstance(enc, str) and len(enc) > 0,
                        }
                    )
    except OSError:
        pass

    return {
        "model": model,
        "cliVersion": cli_version,
        "day": day,
        "events": events,
    }


def _is_machine_prompt(text: str) -> bool:
    t = (text or "").lstrip()
    return t.startswith("dgm\n\nYou were started by another agent through teamup") or (
        "You were started by another agent through teamup." in t[:240]
    )


def _extract_codex_turn_events(fpath: Path) -> tuple[bool, list[tuple[float, str]]]:
    """Extract (epoch, 'user'|'agent') turn timestamps from a Codex rollout JSONL cleanly."""
    events: list[tuple[float, str]] = []
    try:
        with fpath.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"event_msg"' not in line:
                    continue
                if (
                    '"user_message"' not in line
                    and '"agent_message"' not in line
                    and '"task_complete"' not in line
                ):
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("type") != "event_msg":
                    continue
                ts = parse_iso_utc(rec.get("timestamp"))
                if ts is None:
                    continue
                pl = rec.get("payload")
                if not isinstance(pl, dict):
                    continue
                et = pl.get("type")
                if et == "user_message":
                    msg = str(pl.get("message") or "")
                    if _is_machine_prompt(msg):
                        return True, []
                    events.append((ts.timestamp(), "user"))
                elif et in ("agent_message", "task_complete"):
                    events.append((ts.timestamp(), "agent"))
    except OSError:
        return False, []
    return False, events


def _extract_claude_turn_events(fpath: Path) -> tuple[bool, list[tuple[float, str]]]:
    """Extract (epoch, 'user'|'agent') turn timestamps from a Claude Code JSONL cleanly."""
    events: list[tuple[float, str]] = []
    try:
        with fpath.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"user"' not in line and '"assistant"' not in line:
                    continue
                if '"isSidechain":true' in line or '"isSidechain": true' in line:
                    continue
                if '"isMeta":true' in line or '"isMeta": true' in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("isSidechain") or rec.get("isMeta"):
                    continue
                rtype = rec.get("type")
                if rtype not in ("user", "assistant"):
                    continue
                ts = parse_iso_utc(rec.get("timestamp"))
                if ts is None:
                    continue
                msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
                content = msg.get("content")
                if rtype == "user":
                    if isinstance(content, list) and all(
                        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
                    ):
                        continue
                    txt = (
                        content
                        if isinstance(content, str)
                        else " ".join(
                            str(b.get("text") or "")
                            for b in (content or [])
                            if isinstance(b, dict) and b.get("type") == "text"
                        )
                    ).strip()
                    if not txt or txt.startswith("<command-") or txt.startswith("<local-command"):
                        continue
                    if _is_machine_prompt(txt):
                        return True, []
                    events.append((ts.timestamp(), "user"))
                else:
                    has_text = isinstance(content, list) and any(
                        isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()
                        for b in content
                    )
                    if has_text:
                        events.append((ts.timestamp(), "agent"))
    except OSError:
        return False, []
    return False, events


# A wait counts when the agent finished 1 s to 1 h after the prompt.
# A return counts when the next prompt came 5 s to 30 min after the agent finished.
AGENT_WAIT_BOUNDS_SECS: tuple[float, float] = (1.0, 3600.0)
RETURN_LAG_BOUNDS_SECS: tuple[float, float] = (5.0, 1800.0)


def compute_return_lag_and_wait(
    *,
    codex_sessions_dir: Path = DEFAULT_CODEX_SESSIONS_DIR,
    claude_projects_dir: Path = DEFAULT_CLAUDE_PROJECTS_DIR,
    days: int = 7,
    file_cache: dict[str, tuple[int, int, tuple[bool, list[tuple[float, str]]]]] | None = None,
) -> dict[str, Any]:
    """Compute deduplicated agent wait latency and human return lag across recent non-machine sessions."""
    now = _utc_now()
    cutoff_epoch = (now - timedelta(days=max(1, int(days)))).timestamp()

    wait_intervals: list[tuple[float, float]] = []
    return_lag_intervals: list[tuple[float, float]] = []
    agent_waits_s: list[float] = []
    return_lags_s: list[float] = []
    machine_skipped = 0
    human_turns_counted = 0

    def _consume_events(is_machine: bool, events: list[tuple[float, str]]) -> None:
        nonlocal machine_skipped, human_turns_counted
        if is_machine:
            machine_skipped += 1
            return
        pending_prompt_ep: float | None = None
        last_complete_ep: float | None = None
        for ep, kind in events:
            if ep < cutoff_epoch:
                continue
            if kind == "user":
                human_turns_counted += 1
                if last_complete_ep is not None:
                    lag = ep - last_complete_ep
                    if RETURN_LAG_BOUNDS_SECS[0] <= lag <= RETURN_LAG_BOUNDS_SECS[1]:
                        return_lags_s.append(lag)
                        return_lag_intervals.append((last_complete_ep, ep))
                    last_complete_ep = None
                pending_prompt_ep = ep
            elif kind == "agent" and pending_prompt_ep is not None:
                w = ep - pending_prompt_ep
                if AGENT_WAIT_BOUNDS_SECS[0] <= w <= AGENT_WAIT_BOUNDS_SECS[1]:
                    agent_waits_s.append(w)
                    wait_intervals.append((pending_prompt_ep, ep))
                last_complete_ep = ep
                pending_prompt_ep = None

    def _load_or_parse(fpath: Path, extractor: Any) -> tuple[bool, list[tuple[float, str]]] | None:
        try:
            st = fpath.stat()
        except OSError:
            return None
        if st.st_mtime < cutoff_epoch:
            return None
        key = str(fpath)
        cached = file_cache.get(key) if file_cache is not None else None
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
        parsed = extractor(fpath)
        if file_cache is not None:
            file_cache[key] = (st.st_mtime_ns, st.st_size, parsed)
        return parsed

    # Scan recent Codex rollouts
    if codex_sessions_dir.is_dir():
        for root, _, files in os.walk(codex_sessions_dir):
            for fname in files:
                if not fname.endswith(".jsonl"):
                    continue
                res = _load_or_parse(Path(root) / fname, _extract_codex_turn_events)
                if res is not None:
                    _consume_events(res[0], res[1])

    # Scan recent Claude Code sessions (excluding sidechains & machine teamup briefs)
    if claude_projects_dir.is_dir():
        for fpath in claude_projects_dir.glob("*/*.jsonl"):
            res = _load_or_parse(fpath, _extract_claude_turn_events)
            if res is not None:
                _consume_events(res[0], res[1])

    # Merge overlapping intervals so concurrent runs never double-count elapsed minutes
    merged_waits = merge_intervals(wait_intervals)
    merged_lags = merge_intervals(return_lag_intervals)
    dedup_wait_min = round(sum(b - a for a, b in merged_waits) / 60.0, 1)
    dedup_lag_min = round(sum(b - a for a, b in merged_lags) / 60.0, 1)

    return {
        "windowDays": days,
        "humanTurnsObserved": human_turns_counted,
        "machineSessionsExcluded": machine_skipped,
        "completedWaitsCount": len(agent_waits_s),
        "dedupedAgentWaitMinutes": dedup_wait_min,
        "p50AgentWaitSecs": percentile(agent_waits_s, 50),
        "p90AgentWaitSecs": percentile(agent_waits_s, 90),
        "returnLagsCount": len(return_lags_s),
        "dedupedReturnLagMinutes": dedup_lag_min,
        "returnLagMinutesPerDay": round(dedup_lag_min / max(1, days), 1),
        "p50ReturnLagSecs": percentile(return_lags_s, 50),
        "p90ReturnLagSecs": percentile(return_lags_s, 90),
        "agentWaitBoundsSecs": list(AGENT_WAIT_BOUNDS_SECS),
        "returnLagBoundsSecs": list(RETURN_LAG_BOUNDS_SECS),
    }


def inspect_latest_daily_capture(lake_raw_dir: Path = DEFAULT_LAKE_RAW_DIR) -> dict[str, Any]:
    """Read the newest sealed snapshot's manifest.json (strictly read-only)."""
    if not lake_raw_dir.is_dir():
        return {"available": False, "snapshot": None, "permissionGaps": [], "missing": [], "errors": 0}
    candidates = sorted(
        (p for p in lake_raw_dir.iterdir() if p.is_dir() and not p.name.endswith(".partial") and (p / "manifest.json").is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        return {"available": False, "snapshot": None, "permissionGaps": [], "missing": [], "errors": 0}
    latest = candidates[0]
    try:
        doc = json.loads((latest / "manifest.json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {"available": False, "snapshot": latest.name, "permissionGaps": [], "missing": [], "errors": 0}
    return {
        "available": True,
        "snapshot": doc.get("snapshot") or latest.name,
        "capturedAtUtc": doc.get("capturedAtUtc"),
        "filesCount": int(doc.get("filesCount") or 0),
        "totalBytes": int(doc.get("totalBytes") or 0),
        "errors": int(doc.get("errors") or 0),
        "permissionGaps": list(doc.get("permission_gaps") or []),
        "missing": list(doc.get("missing") or []),
    }


class ObservabilityService:
    """Cached, thread-safe Phase 4 observability, attention, cost, and watchdog service."""

    def __init__(
        self,
        *,
        corpus_engine: Any = None,
        teamup_service: Any = None,
        telemetry_db: Path = DEFAULT_TELEMETRY_DB,
        codex_sessions_dir: Path = DEFAULT_CODEX_SESSIONS_DIR,
        codex_config_path: Path = DEFAULT_CODEX_CONFIG,
        codex_models_cache_path: Path = DEFAULT_CODEX_MODELS_CACHE,
        claude_projects_dir: Path = DEFAULT_CLAUDE_PROJECTS_DIR,
        lake_raw_dir: Path = DEFAULT_LAKE_RAW_DIR,
        ledger_path: Path = DEFAULT_LEDGER_PATH,
        cache_ttl_s: float = 30.0,
    ) -> None:
        self.corpus_engine = corpus_engine
        self.teamup_service = teamup_service
        self.telemetry_db = Path(telemetry_db)
        self.codex_sessions_dir = Path(codex_sessions_dir)
        self.codex_config_path = Path(codex_config_path)
        self.codex_models_cache_path = Path(codex_models_cache_path)
        self.claude_projects_dir = Path(claude_projects_dir)
        self.lake_raw_dir = Path(lake_raw_dir)
        self.ledger_path = Path(ledger_path)
        self.cache_ttl_s = max(1.0, float(cache_ttl_s))

        self._lock = threading.Lock()
        self._cache: dict[int, tuple[float, dict[str, Any]]] = {}
        self._rollout_scan_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        self._wait_scan_cache: dict[str, tuple[int, int, tuple[bool, list[tuple[float, str]]]]] = {}

    def _warehouse_activity(self, days: int) -> dict[str, Any]:
        if self.corpus_engine is None:
            return {"available": False, "dailyByProduct": [], "topModels": []}
        try:
            cutoff_utc = _utc_now() - timedelta(days=max(1, int(days)))
            cur = self.corpus_engine.cursor()
            daily_rows = cur.execute(
                """
                SELECT strftime(ts_utc, '%Y-%m-%d') AS day,
                       product,
                       count(*) AS events,
                       count(DISTINCT session_id) AS sessions
                FROM events
                WHERE ts_utc >= ?
                GROUP BY 1, 2
                ORDER BY 1 ASC, 3 DESC
                """,
                [cutoff_utc],
            ).fetchall()
            model_rows = cur.execute(
                """
                SELECT model,
                       count(*) AS events,
                       sum(CASE WHEN kind = 'thinking' THEN 1 ELSE 0 END) AS thinking_events
                FROM events
                WHERE ts_utc >= ?
                  AND model IS NOT NULL AND model != ''
                GROUP BY 1
                ORDER BY 2 DESC
                LIMIT 10
                """,
                [cutoff_utc],
            ).fetchall()
            return {
                "available": True,
                "dailyByProduct": [
                    {"day": str(r[0]), "product": str(r[1]), "events": int(r[2]), "sessions": int(r[3])}
                    for r in daily_rows
                    if r[0]
                ],
                "topModels": [
                    {"model": str(r[0]), "events": int(r[1]), "thinkingEvents": int(r[2])}
                    for r in model_rows
                ],
            }
        except Exception as exc:
            return {"available": False, "error": str(exc), "dailyByProduct": [], "topModels": []}

    def _teamup_cost_summary(self) -> dict[str, Any]:
        if self.teamup_service is None:
            return {"available": False, "rootsCount": 0, "totalDedupedCostUsd": 0.0, "roots": [], "rootsByCost": [], "unknownCostRoots": 0, "openFindingsTotal": 0}
        try:
            listing = self.teamup_service.list_teamups({})
            items = list(listing.get("items") or [])
            total_cost = 0.0
            open_findings = 0
            roots_summary = []
            for it in items:
                c = it.get("dedupedCostUsd")
                if isinstance(c, (int, float)):
                    total_cost += float(c)
                findings_total = int(it.get("findingCount") or 0)
                verified_total = int(it.get("verifiedFindingCount") or 0)
                open_findings += max(0, findings_total - verified_total)
                roots_summary.append(
                    {
                        "rootId": it.get("rootId"),
                        "label": it.get("label"),
                        "repoName": it.get("repoName"),
                        "launchCount": int(it.get("launchCount") or 0),
                        "thinkingCount": int(it.get("thinkingCount") or 0),
                        "dedupedCostUsd": c,
                        "providers": list(it.get("providers") or []),
                        "latestTsUtc": it.get("latestTsUtc"),
                    }
                )
            known_cost = [r for r in roots_summary if isinstance(r["dedupedCostUsd"], (int, float))]
            unknown_cost = [r for r in roots_summary if not isinstance(r["dedupedCostUsd"], (int, float))]
            known_cost.sort(key=lambda r: float(r["dedupedCostUsd"]), reverse=True)
            return {
                "available": True,
                "rootsCount": len(items),
                "totalDedupedCostUsd": round(total_cost, 6),
                "openFindingsTotal": open_findings,
                "roots": roots_summary[:8],
                "rootsByCost": known_cost + unknown_cost,
                "unknownCostRoots": len(unknown_cost),
            }
        except Exception as exc:
            return {"available": False, "error": str(exc), "rootsCount": 0, "totalDedupedCostUsd": 0.0, "roots": [], "rootsByCost": [], "unknownCostRoots": 0, "openFindingsTotal": 0}

    def _build_friction_detectors(
        self,
        attention: dict[str, Any],
        wait_lag: dict[str, Any],
        watchdog: dict[str, Any],
        capture: dict[str, Any],
        cost: dict[str, Any],
    ) -> list[dict[str, Any]]:
        detectors: list[dict[str, Any]] = []

        # 1. Reasoning summary coverage drop
        wd_alerts = watchdog.get("alerts") or []
        detectors.append(
            {
                "id": "reasoning_summary_coverage",
                "title": "Codex reasoning-summary coverage",
                "status": "alert" if watchdog.get("status") == "alert" else ("warn" if wd_alerts else "ok"),
                "metric": (
                    f"{watchdog['totals']['summaryCoveragePct']}% ({watchdog['totals']['withSummary']}/{watchdog['totals']['reasoningBlocks']})"
                    if watchdog["totals"].get("summaryCoveragePct") is not None
                    else "no blocks"
                ),
                "detail": wd_alerts[0]["detail"] if wd_alerts else "All recent Codex models emitting summaries as configured.",
            }
        )

        # 2. Human return lag
        lag_day = float(wait_lag.get("returnLagMinutesPerDay") or 0.0)
        detectors.append(
            {
                "id": "return_lag_tax",
                "title": "Human return lag after agent completes",
                "status": "warn" if lag_day >= 30.0 else "ok",
                "metric": f"{lag_day} min/day (p50 {wait_lag.get('p50ReturnLagSecs') or 0}s)",
                "detail": (
                    f"Deduped {wait_lag.get('dedupedReturnLagMinutes', 0)} min over {wait_lag.get('windowDays', 7)}d "
                    f"({wait_lag.get('machineSessionsExcluded', 0)} machine sessions excluded)."
                ),
            }
        )

        # 3. Context-switch intensity
        sw_hr = float(attention.get("switchesPerAttendedHour") or 0.0)
        detectors.append(
            {
                "id": "context_switch_intensity",
                "title": "App context switches per attended hour",
                "status": "warn" if sw_hr >= 40.0 else "ok",
                "metric": f"{sw_hr}/hr ({attention.get('attendedFocusHours', 0)}h attended)",
                "detail": (
                    f"Subtracted {attention.get('idleOverlapHours', 0)}h idle overlap from "
                    f"{attention.get('rawFocusHours', 0)}h raw focus."
                ),
            }
        )

        # 4. Daily capture TCC permission gaps
        pgaps = capture.get("permissionGaps") or []
        detectors.append(
            {
                "id": "daily_capture_tcc_gaps",
                "title": "Daily capture macOS TCC gaps",
                "status": "warn" if pgaps else ("ok" if capture.get("available") else "warn"),
                "metric": f"{len(pgaps)} gap(s) · {capture.get('errors', 0)} err",
                "detail": (
                    f"Latest sealed snapshot {capture.get('snapshot') or 'none'}: "
                    + (", ".join(g.get("key", "") for g in pgaps[:3]) if pgaps else "all configured sources captured.")
                ),
            }
        )

        # 5. Voice dictation NULL duration / failure health
        voice = attention.get("voice") or {}
        v_null = int(voice.get("nullDurationCount") or 0)
        detectors.append(
            {
                "id": "voice_telemetry_integrity",
                "title": "Voice dictation telemetry completeness",
                "status": "warn" if v_null > 0 else "ok",
                "metric": f"{voice.get('totalEvents', 0)} events · {v_null} null dur",
                "detail": (
                    f"Success rate {voice.get('okRatePct') if voice.get('okRatePct') is not None else 'n/a'}%, "
                    f"{voice.get('totalAudioMinutes', 0)} audio min, p50 inference {voice.get('p50InferenceSecs') or 'n/a'}s."
                ),
            }
        )

        # 6. Shell command failure rate
        shell = attention.get("shell") or {}
        s_fail_pct = shell.get("failureRatePct")

        def _fmt_ms(val: Any) -> str:
            if not isinstance(val, (int, float)):
                return "0 ms"
            if val < 1000:
                return f"{round(val)} ms"
            if val < 60_000:
                return f"{val / 1000.0:.1f} s"
            if val < 3_600_000:
                return f"{val / 60_000.0:.1f} min"
            return f"{val / 3_600_000.0:.1f} h"

        detectors.append(
            {
                "id": "shell_failure_rate",
                "title": "Local shell command failure rate",
                "status": "warn" if isinstance(s_fail_pct, (int, float)) and s_fail_pct >= 25.0 else "ok",
                "metric": f"{s_fail_pct if s_fail_pct is not None else 0}% ({shell.get('failureCount', 0)}/{shell.get('totalEvents', 0)})",
                "detail": f"p50 {_fmt_ms(shell.get('p50DurationMs'))} · p90 {_fmt_ms(shell.get('p90DurationMs'))}.",
            }
        )

        # 7. Open review board findings
        open_f = int(cost.get("openFindingsTotal") or 0)
        detectors.append(
            {
                "id": "open_board_findings",
                "title": "Unresolved cross-agent review findings",
                "status": "warn" if open_f > 0 else "ok",
                "metric": f"{open_f} open across {cost.get('rootsCount', 0)} root(s)",
                "detail": "Open Runs to read each finding. Stored proofs stay inspect_only.",
            }
        )

        return detectors

    def get_snapshot(self, *, days: int = 14, refresh: bool = False) -> dict[str, Any]:
        t0 = time.perf_counter()
        days_clamped = max(1, min(90, int(days)))
        now_mono = time.monotonic()

        with self._lock:
            cached = self._cache.get(days_clamped)
            if cached is not None and not refresh and (now_mono - cached[0]) < self.cache_ttl_s:
                out = dict(cached[1])
                out["cached"] = True
                out["queryMs"] = round((time.perf_counter() - t0) * 1000.0, 1)
                return out

        attention = compute_telemetry_attention(self.telemetry_db, days=days_clamped)
        wait_lag = compute_return_lag_and_wait(
            codex_sessions_dir=self.codex_sessions_dir,
            claude_projects_dir=self.claude_projects_dir,
            days=days_clamped,
            file_cache=self._wait_scan_cache,
        )
        watchdog = compute_reasoning_summary_watchdog(
            codex_sessions_dir=self.codex_sessions_dir,
            codex_config_path=self.codex_config_path,
            codex_models_cache_path=self.codex_models_cache_path,
            days=days_clamped,
            file_cache=self._rollout_scan_cache,
        )
        capture = inspect_latest_daily_capture(self.lake_raw_dir)
        warehouse = self._warehouse_activity(days_clamped)
        cost = self._teamup_cost_summary()
        friction = self._build_friction_detectors(attention, wait_lag, watchdog, capture, cost)

        snapshot: dict[str, Any] = {
            "ok": True,
            "generatedAtUtc": _utc_now_iso(),
            "windowDays": days_clamped,
            "cached": False,
            "attention": attention,
            "waitAndReturnLag": wait_lag,
            "reasoningWatchdog": watchdog,
            "dailyCapture": capture,
            "warehouseActivity": warehouse,
            "costIntelligence": cost,
            "frictionDetectors": friction,
            "metricWindows": {
                "attention": {"scope": "window", "windowDays": days_clamped},
                "waitAndReturnLag": {"scope": "window", "windowDays": days_clamped},
                "reasoningWatchdog": {"scope": "window", "windowDays": days_clamped},
                "warehouseActivity": {"scope": "window", "windowDays": days_clamped},
                "costIntelligence": {"scope": "allIndexedRuns", "windowDays": None},
                "dailyCapture": {"scope": "latestSealedSnapshot", "windowDays": None},
            },
            "queryMs": round((time.perf_counter() - t0) * 1000.0, 1),
        }
        with self._lock:
            self._cache[days_clamped] = (time.monotonic(), snapshot)
        return snapshot
