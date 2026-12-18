"""Read-only Teamup Replay and Vault Integrity API layer for TF Insights.

Provides three HTTP endpoints wired into v2/inspector/server.py:
  - GET /api/teamups               List all discovered Teamup roots with cached summaries.
  - GET /api/teamup?rootId=...     Full decoded Teamup Replay payload (launches, attempts,
                                   provider sessions, deduplicated billing observations,
                                   board messages with trace anchors & quoted reasoning
                                   excerpts, inspect-only findings, and untruncated traces).
                                   Optional &eventId=... returns 100% untruncated event detail.
  - GET /api/integrity             Live trace integrity invariants, integrity ledger,
                                   Phase 0 rescue archive manifest, isolated restore drill
                                   proof, Claude retention, Codex config, and launchd status.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
V2_ROOT = HERE.parent
REPO_ROOT = V2_ROOT.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from readers import teamupDecoder  # noqa: E402

HOME = Path.home()
DEFAULT_INVARIANTS_PATH = REPO_ROOT / "invariants.json"
DEFAULT_LEDGER_PATH = HOME / "data" / "aiCorpus" / "curated" / "modelIntegrityLedger.jsonl"
DEFAULT_RESCUE_MANIFEST_PATH = (
    HOME / "data" / "aiCorpus" / "lake" / "raw" / "20261211_phase0Rescue" / "manifest.json"
)
DEFAULT_RESTORE_DRILL_PATH = HOME / "data" / "aiCorpus" / "curated" / "lastRestoreDrill.json"
DEFAULT_CLAUDE_SETTINGS_PATH = HOME / ".claude" / "settings.json"
DEFAULT_CLAUDE_BACKUP_PATH = HOME / ".claude" / "settings.json.bak.20261211"
DEFAULT_CODEX_CONFIG_PATH = HOME / ".codex" / "config.toml"
DEFAULT_CODEX_MODELS_CACHE_PATH = HOME / ".codex" / "models_cache.json"
DEFAULT_LAUNCHD_LABEL = "com.tenfourlabs.tfinsights.capture"
DEFAULT_LAUNCHD_PLIST = HOME / "Library" / "LaunchAgents" / f"{DEFAULT_LAUNCHD_LABEL}.plist"

INLINE_TEXT_CAP = 250_000
INLINE_JSON_CAP = 250_000
CACHE_TTL_SECONDS = 60.0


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


def _camel_billing(obs: dict[str, Any] | None) -> dict[str, Any] | None:
    if not obs:
        return None
    return {
        "billingId": obs.get("billing_id") or "",
        "launchId": obs.get("launch_id") or "",
        "launchName": obs.get("launch_name") or "",
        "attemptId": obs.get("attempt_id") or "",
        "provider": obs.get("provider") or "",
        "providerSessionId": obs.get("provider_session_id"),
        "model": obs.get("model"),
        "scope": obs.get("scope") or "",
        "costScope": obs.get("cost_scope") or "",
        "costStatus": obs.get("cost_status") or "",
        "costUsd": obs.get("cost_usd"),
        "inputTokens": obs.get("input_tokens"),
        "cacheReadInputTokens": obs.get("cache_read_input_tokens"),
        "cacheCreationInputTokens": obs.get("cache_creation_input_tokens"),
        "outputTokens": obs.get("output_tokens"),
        "thinkingTokens": obs.get("thinking_tokens"),
        "durationMs": obs.get("duration_ms"),
        "numTurns": obs.get("num_turns"),
        "observedIn": list(obs.get("observed_in") or []),
        "dedupedDuplicateReports": int(obs.get("deduped_duplicate_reports") or 0),
        "includedInLaunchTotal": bool(obs.get("included_in_launch_total", True)),
    }


def _camel_event(ev: dict[str, Any], *, untruncated: bool = False) -> dict[str, Any]:
    raw_text = ev.get("text") or ""
    cjson = ev.get("content_json")
    raw_json_str = ""
    if cjson is not None:
        raw_json_str = (
            cjson
            if isinstance(cjson, str)
            else json.dumps(cjson, ensure_ascii=False, separators=(",", ":"), default=str)
        )
    content_bytes = len(raw_json_str.encode("utf-8", "replace")) if raw_json_str else 0

    if untruncated:
        text_out = raw_text
        text_truncated = False
        content_out = cjson
        content_truncated = False
    else:
        text_out = raw_text[:INLINE_TEXT_CAP]
        text_truncated = len(raw_text) > INLINE_TEXT_CAP
        if content_bytes > INLINE_JSON_CAP:
            content_truncated = True
            content_out = {
                "_truncated": True,
                "_bytes": content_bytes,
                "_snippet": raw_json_str[:16_000],
            }
        else:
            content_truncated = False
            content_out = cjson

    return {
        "eventId": ev.get("event_id") or "",
        "launchId": ev.get("launch_id") or "",
        "launchName": ev.get("launch_name") or "",
        "attemptId": ev.get("attempt_id") or "",
        "attemptIndex": int(ev.get("attempt_index") or 1),
        "provider": ev.get("provider") or "",
        "providerSessionId": ev.get("provider_session_id"),
        "model": ev.get("model") or "",
        "seq": int(ev.get("seq") or 0),
        "lineNo": int(ev.get("line_no") or 0),
        "blockIndex": int(ev.get("block_index") or 0),
        "tsUtc": ev.get("ts_utc"),
        "tsSource": ev.get("ts_source") or "event",
        "nativeId": ev.get("native_id") or "",
        "role": ev.get("role") or "",
        "kind": ev.get("kind") or "",
        "text": text_out,
        "textTruncated": text_truncated,
        "textChars": len(raw_text),
        "contentJson": content_out,
        "contentTruncated": content_truncated,
        "contentBytes": content_bytes,
        "opaqueFields": list(ev.get("opaque_fields") or []),
        "locator": ev.get("locator") or "",
        "sourceFlags": ev.get("source_flags") or {},
    }


def _camel_board(board: dict[str, Any] | None) -> dict[str, Any]:
    if not board:
        return {
            "exists": False,
            "boardPath": None,
            "boardSha256": None,
            "stats": {
                "agents": 0,
                "messages": 0,
                "findings": 0,
                "verifiedFindings": 0,
                "rounds": 0,
                "traceAnchors": 0,
                "quotedExcerpts": 0,
            },
            "agents": [],
            "rounds": [],
            "messages": [],
            "findings": [],
        }

    raw_stats = board.get("stats") or {}
    messages_out = []
    for m in board.get("messages") or []:
        messages_out.append(
            {
                "id": m.get("id"),
                "tsUtc": m.get("ts_utc") or m.get("ts"),
                "sender": m.get("sender") or "",
                "recipient": m.get("recipient") or "",
                "thread": m.get("thread") or "",
                "kind": m.get("kind") or "",
                "body": m.get("body") or "",
                "refs": m.get("refs") or "",
                "replyTo": m.get("reply_to"),
                "status": m.get("status") or "",
                "traceAnchors": list(m.get("trace_anchors") or []),
                "quotedReasoningExcerpts": list(m.get("quoted_reasoning_excerpts") or []),
            }
        )

    findings_out = []
    for f in board.get("findings") or []:
        findings_out.append(
            {
                "id": f.get("id"),
                "thread": f.get("thread") or "",
                "key": f.get("key") or "",
                "severity": f.get("severity") or "",
                "location": f.get("location") or "",
                "body": f.get("body") or "",
                "reporter": f.get("reporter") or "",
                "round": f.get("round"),
                "state": f.get("state") or "",
                "fixer": f.get("fixer"),
                "commitSha": f.get("commit_sha"),
                "proof": f.get("proof") or "",
                "reason": f.get("reason"),
                "checkOutput": f.get("check_output") or "",
                "proofCwd": f.get("proof_cwd") or "",
                "revision": f.get("revision"),
                "createdTsUtc": f.get("created_ts_utc") or f.get("created_ts"),
                "updatedTsUtc": f.get("updated_ts_utc") or f.get("updated_ts"),
                "proofMode": "inspect_only",
                "proofExecutable": False,
            }
        )

    agents_out = [
        {
            "name": a.get("name") or "",
            "provider": a.get("provider") or "",
            "parent": a.get("parent"),
            "registeredTs": a.get("registered_ts"),
            "lastSeenTs": a.get("last_seen_ts"),
            "meta": a.get("meta_parsed") if isinstance(a.get("meta_parsed"), dict) else {},
        }
        for a in (board.get("agents") or [])
    ]

    rounds_out = [
        {
            "id": r.get("id"),
            "thread": r.get("thread") or "",
            "agent": r.get("agent") or "",
            "session": r.get("session") or "",
            "tsUtc": r.get("ts_utc") or r.get("ts"),
        }
        for r in (board.get("rounds") or [])
    ]

    return {
        "exists": bool(board.get("exists", False)),
        "boardPath": board.get("board_path"),
        "boardSha256": board.get("board_sha256"),
        "stats": {
            "agents": int(raw_stats.get("agents", len(agents_out))),
            "messages": int(raw_stats.get("messages", len(messages_out))),
            "findings": int(raw_stats.get("findings", len(findings_out))),
            "verifiedFindings": int(
                raw_stats.get(
                    "verified_findings",
                    sum(1 for f in findings_out if f["state"] == "verified"),
                )
            ),
            "rounds": int(raw_stats.get("rounds", len(rounds_out))),
            "traceAnchors": int(
                raw_stats.get(
                    "trace_anchors",
                    sum(len(m["traceAnchors"]) for m in messages_out),
                )
            ),
            "quotedExcerpts": int(
                raw_stats.get(
                    "quoted_excerpts",
                    sum(len(m["quotedReasoningExcerpts"]) for m in messages_out),
                )
            ),
        },
        "agents": agents_out,
        "rounds": rounds_out,
        "messages": messages_out,
        "findings": findings_out,
        "traceAnchors": list(board.get("trace_anchors") or []),
        "teamRuns": list(board.get("team_runs") or []),
        "teamParticipants": list(board.get("team_participants") or []),
        "interventions": list(board.get("interventions") or []),
    }


def _read_codex_reasoning_summary(config_path: Path) -> str | None:
    if not config_path.is_file():
        return None
    try:
        text = config_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r'^\s*model_reasoning_summary\s*=\s*"([^"]+)"', text, re.M)
    return m.group(1) if m else None


def _inspect_codex_models_cache(cache_path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {
        "exists": cache_path.is_file(),
        "path": str(cache_path),
        "clientVersion": None,
        "totalModels": 0,
        "noneSummaryModelsCount": 0,
        "missingSupportsFlagCount": 0,
        "catalogSummaryDrift": False,
    }
    if not cache_path.is_file():
        return out
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return out
    if not isinstance(raw, dict):
        return out
    out["clientVersion"] = raw.get("client_version")
    models = raw.get("models") if isinstance(raw.get("models"), list) else []
    out["totalModels"] = len(models)
    none_cnt = 0
    missing_flag_cnt = 0
    for m in models:
        if not isinstance(m, dict):
            continue
        if str(m.get("default_reasoning_summary") or "").lower() == "none":
            none_cnt += 1
        if "supports_reasoning_summaries" not in m:
            missing_flag_cnt += 1
    out["noneSummaryModelsCount"] = none_cnt
    out["missingSupportsFlagCount"] = missing_flag_cnt
    out["catalogSummaryDrift"] = bool(models and (none_cnt > 0 or missing_flag_cnt == len(models)))
    return out


def _check_launchd_status(label: str, plist_path: Path) -> dict[str, Any]:
    installed = plist_path.is_file()
    loaded = False
    state = "not_installed" if not installed else "unloaded"
    uid = os.getuid()
    target = f"gui/{uid}/{label}"
    try:
        proc = subprocess.run(
            ["launchctl", "print", target],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            loaded = True
            m = re.search(r"^\s*state\s*=\s*(.+)$", proc.stdout, re.M)
            state = m.group(1).strip() if m else "loaded"
    except Exception:
        pass
    return {
        "label": label,
        "plistPath": str(plist_path),
        "plistInstalled": installed,
        "loaded": loaded,
        "state": state,
        "schedule": "Daily 03:30 local time",
    }


class TeamupApiService:
    """Thread-safe cached Teamup replay and Vault integrity service."""

    def __init__(
        self,
        *,
        invariants_path: Path = DEFAULT_INVARIANTS_PATH,
        ledger_path: Path = DEFAULT_LEDGER_PATH,
        rescue_manifest_path: Path = DEFAULT_RESCUE_MANIFEST_PATH,
        restore_drill_path: Path = DEFAULT_RESTORE_DRILL_PATH,
        claude_settings_path: Path = DEFAULT_CLAUDE_SETTINGS_PATH,
        claude_backup_path: Path = DEFAULT_CLAUDE_BACKUP_PATH,
        codex_config_path: Path = DEFAULT_CODEX_CONFIG_PATH,
        codex_models_cache_path: Path = DEFAULT_CODEX_MODELS_CACHE_PATH,
        launchd_label: str = DEFAULT_LAUNCHD_LABEL,
        launchd_plist_path: Path = DEFAULT_LAUNCHD_PLIST,
        extra_roots: list[Path] | None = None,
        include_rescue: bool = True,
    ) -> None:
        self.invariants_path = invariants_path
        self.ledger_path = ledger_path
        self.rescue_manifest_path = rescue_manifest_path
        self.restore_drill_path = restore_drill_path
        self.claude_settings_path = claude_settings_path
        self.claude_backup_path = claude_backup_path
        self.codex_config_path = codex_config_path
        self.codex_models_cache_path = codex_models_cache_path
        self.launchd_label = launchd_label
        self.launchd_plist_path = launchd_plist_path
        self.extra_roots = extra_roots
        self.include_rescue = include_rescue

        self._lock = threading.Lock()
        self._cache_ts: float = 0.0
        self._roots_meta: dict[str, dict[str, Any]] = {}
        self._roots_order: list[str] = []
        self._decoded_cache: dict[str, dict[str, Any]] = {}
        self._summary_items: list[dict[str, Any]] = []

    def _build_root_summary(
        self,
        meta: dict[str, Any],
        decoded: dict[str, Any],
    ) -> dict[str, Any]:
        s = decoded.get("summary") or {}
        u = decoded.get("usage_summary") or {}
        return {
            "rootId": meta["root_id"],
            "label": meta["label"],
            "repoName": meta["repo_name"],
            "source": meta["source"],
            "rootPath": meta["root_path"],
            "isFirstProof": bool(meta.get("is_first_proof")),
            "hasBoard": bool(meta.get("has_board")),
            "launchCount": int(s.get("launch_count", 0)),
            "attemptCount": int(s.get("attempt_count", 0)),
            "providerSessionCount": int(s.get("provider_session_count", 0)),
            "completedCount": int(s.get("completed_count", 0)),
            "timeoutCount": int(s.get("timeout_count", 0)),
            "errorCount": int(s.get("error_count", 0)),
            "providers": list(s.get("providers") or []),
            "models": list(s.get("models") or []),
            "boardMessageCount": int(s.get("board_message_count", 0)),
            "findingCount": int(s.get("finding_count", 0)),
            "verifiedFindingCount": int(s.get("verified_finding_count", 0)),
            "roundCount": int(s.get("round_count", 0)),
            "thinkingCount": int(s.get("thinking_count", 0)),
            "thinkingChars": int(s.get("thinking_chars", 0)),
            "opaqueBlockCount": int(s.get("opaque_block_count", 0)),
            "traceAnchorCount": int(s.get("trace_anchor_count", 0)),
            "quotedExcerptCount": int(s.get("quoted_excerpt_count", 0)),
            "dedupedCostUsd": u.get("deduped_total_cost_usd"),
            "sumLaunchReportedCostUsd": u.get("sum_launch_reported_cost_usd"),
            "hasCumulativeResumedCost": bool(u.get("has_cumulative_resumed_cost", False)),
            "earliestTsUtc": s.get("earliest_ts_utc"),
            "latestTsUtc": s.get("latest_ts_utc") or meta.get("latest_mtime_utc"),
        }

    def _ensure_index(self, refresh: bool = False) -> None:
        now = time.monotonic()
        with self._lock:
            if not refresh and self._summary_items and (now - self._cache_ts) < CACHE_TTL_SECONDS:
                return

        discovered = teamupDecoder.discover_teamup_roots(
            extra_roots=self.extra_roots,
            include_rescue=self.include_rescue,
        )
        new_meta: dict[str, dict[str, Any]] = {}
        new_order: list[str] = []
        new_decoded: dict[str, dict[str, Any]] = {}
        new_items: list[dict[str, Any]] = []

        for meta in discovered:
            rid = meta["root_id"]
            decoded = teamupDecoder.decode_teamup_root(
                meta["root_path"],
                board_path=meta["board_path"],
                root_id=rid,
                label=meta["label"],
            )
            new_meta[rid] = meta
            new_order.append(rid)
            new_decoded[rid] = decoded
            new_items.append(self._build_root_summary(meta, decoded))

        # Keep First Proof pinned at top, then sort by latest activity descending
        def sort_key(item: dict[str, Any]) -> tuple[int, str, int, str]:
            return (
                0 if item["isFirstProof"] else 1,
                "" if item["isFirstProof"] else ("0" if item["latestTsUtc"] else "1"),
                -item["launchCount"] - item["findingCount"],
                item["label"].lower(),
            )

        pinned = [x for x in new_items if x["isFirstProof"]]
        others = [x for x in new_items if not x["isFirstProof"]]
        others.sort(
            key=lambda x: (
                x["latestTsUtc"] or "",
                x["launchCount"],
                x["findingCount"],
                x["boardMessageCount"],
            ),
            reverse=True,
        )
        ordered_items = pinned + others

        with self._lock:
            self._roots_meta = new_meta
            self._roots_order = [x["rootId"] for x in ordered_items]
            self._decoded_cache = new_decoded
            self._summary_items = ordered_items
            self._cache_ts = time.monotonic()

    def list_teamups(self, qs: dict[str, list[str]] | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()
        qs = qs or {}
        refresh = _first_param(qs, "refresh") == "1"
        self._ensure_index(refresh=refresh)

        q = _first_param(qs, "q").lower()
        provider = _first_param(qs, "provider").lower()
        source = _first_param(qs, "source").lower()

        with self._lock:
            items = list(self._summary_items)

        if q:
            items = [
                x
                for x in items
                if q in x["label"].lower()
                or q in x["repoName"].lower()
                or q in x["rootId"].lower()
                or any(q in m.lower() for m in x["models"])
            ]
        if provider:
            items = [x for x in items if provider in [p.lower() for p in x["providers"]]]
        if source:
            items = [x for x in items if x["source"].lower() == source]

        total_deduped_cost = round(
            sum(float(x["dedupedCostUsd"]) for x in items if isinstance(x.get("dedupedCostUsd"), (int, float))),
            6,
        )
        return {
            "total": len(items),
            "summary": {
                "totalRoots": len(items),
                "totalLaunches": sum(x["launchCount"] for x in items),
                "totalCompleted": sum(x["completedCount"] for x in items),
                "totalTimeouts": sum(x["timeoutCount"] for x in items),
                "totalFindings": sum(x["findingCount"] for x in items),
                "totalVerifiedFindings": sum(x["verifiedFindingCount"] for x in items),
                "totalBoardMessages": sum(x["boardMessageCount"] for x in items),
                "totalDedupedCostUsd": total_deduped_cost,
            },
            "items": items,
            "queryMs": round((time.perf_counter() - t0) * 1000, 1),
        }

    def get_teamup(self, root_id: str, qs: dict[str, list[str]] | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()
        qs = qs or {}
        refresh = _first_param(qs, "refresh") == "1"
        self._ensure_index(refresh=refresh)

        with self._lock:
            meta = self._roots_meta.get(root_id)
            decoded = self._decoded_cache.get(root_id)

        if not meta or not decoded:
            return {"error": f"Teamup root not found: {root_id}", "status": 404}

        # Untruncated single-event detail fallback (INV-02: zero truncation cap)
        wanted_event_id = _first_param(qs, "eventId")
        if wanted_event_id:
            for ev in decoded.get("events") or []:
                if ev.get("event_id") == wanted_event_id:
                    return {
                        "rootId": root_id,
                        "event": _camel_event(ev, untruncated=True),
                        "queryMs": round((time.perf_counter() - t0) * 1000, 1),
                    }
            return {"error": f"Teamup event not found: {wanted_event_id}", "status": 404}

        launch_filter = _first_param(qs, "launchId")
        kind_filter = _first_param(qs, "kind")
        limit = _int_param(qs, "limit", 600, 1, 5000)
        offset = _int_param(qs, "offset", 0, 0, 500_000)

        s = decoded.get("summary") or {}
        u = decoded.get("usage_summary") or {}

        launches_out = []
        for l in decoded.get("launches") or []:
            prompt_text = l.get("prompt_text") or ""
            reply_text = l.get("reply_text") or ""
            st = l.get("stats") or {}
            launches_out.append(
                {
                    "launchId": l.get("launch_id") or "",
                    "launchName": l.get("launch_name") or "",
                    "isFirstProofLaunch": (l.get("launch_name") in teamupDecoder.FIRST_PROOF_LAUNCH_NAMES),
                    "runDir": l.get("run_dir") or "",
                    "provider": l.get("provider") or "",
                    "agent": l.get("agent") or "",
                    "model": l.get("model") or "",
                    "state": l.get("state") or "",
                    "exitCode": l.get("exit_code"),
                    "providerSessionId": l.get("provider_session_id"),
                    "thread": l.get("thread"),
                    "cwd": l.get("cwd") or "",
                    "briefPath": l.get("brief_path") or "",
                    "openMode": bool(l.get("open_mode")),
                    "writeMode": bool(l.get("write_mode")),
                    "startedUtc": l.get("started_utc") or l.get("started"),
                    "endedUtc": l.get("ended_utc") or l.get("ended"),
                    "verdict": l.get("verdict"),
                    "verdictText": l.get("verdict_text"),
                    "rawEventLineCount": int(l.get("raw_event_line_count") or 0),
                    "eventsSha256": l.get("events_sha256"),
                    "resultSha256": l.get("result_sha256"),
                    "decisionCapture": l.get("decision_capture"),
                    "promptPreview": prompt_text[:INLINE_TEXT_CAP],
                    "promptChars": len(prompt_text),
                    "replyPreview": reply_text[:INLINE_TEXT_CAP],
                    "replyChars": len(reply_text),
                    "canonicalBilling": _camel_billing(l.get("canonical_billing")),
                    "stats": {
                        "decodedEvents": int(st.get("decoded_events", len(l.get("events") or []))),
                        "thinkingCount": int(st.get("thinking_count", 0)),
                        "thinkingChars": int(st.get("thinking_chars", 0)),
                        "toolCallCount": int(st.get("tool_call_count", 0)),
                        "toolResultCount": int(st.get("tool_result_count", 0)),
                        "opaqueBlockCount": int(st.get("opaque_block_count", 0)),
                    },
                }
            )

        attempts_out = [
            {
                "attemptId": a.get("attempt_id") or "",
                "launchId": a.get("launch_id") or "",
                "launchName": a.get("launch_name") or "",
                "attemptIndex": int(a.get("attempt_index") or 1),
                "provider": a.get("provider") or "",
                "providerSessionId": a.get("provider_session_id"),
                "model": a.get("model") or "",
                "state": a.get("state") or "",
                "exitCode": a.get("exit_code"),
                "startedUtc": a.get("started_utc"),
                "endedUtc": a.get("ended_utc"),
                "rawEventLineCount": int(a.get("raw_event_line_count") or 0),
            }
            for a in (decoded.get("attempts") or [])
        ]

        sessions_out = [
            {
                "provider": ps.get("provider") or "",
                "providerSessionId": ps.get("provider_session_id") or "",
                "models": list(ps.get("models") or []),
                "launchIds": list(ps.get("launch_ids") or []),
                "launchNames": list(ps.get("launch_names") or []),
                "attemptCount": int(ps.get("attempt_count") or 0),
                "states": list(ps.get("states") or []),
                "rawEventLineCount": int(ps.get("raw_event_line_count") or 0),
                "thinkingCount": int(ps.get("thinking_count") or 0),
                "thinkingChars": int(ps.get("thinking_chars") or 0),
                "opaqueBlockCount": int(ps.get("opaque_block_count") or 0),
                "earliestTsUtc": ps.get("earliest_ts_utc"),
                "latestTsUtc": ps.get("latest_ts_utc"),
                "inferredFromTimestamps": bool(ps.get("inferred_from_timestamps", False)),
            }
            for ps in (decoded.get("provider_sessions") or [])
        ]

        billing_out = [
            b for b in (_camel_billing(o) for o in (decoded.get("billing_observations") or [])) if b is not None
        ]

        raw_events = decoded.get("events") or []
        if launch_filter:
            raw_events = [
                e
                for e in raw_events
                if e.get("launch_id") == launch_filter or e.get("launch_name") == launch_filter
            ]
        if kind_filter:
            allowed_kinds = {k.strip() for k in kind_filter.split(",") if k.strip()}
            raw_events = [e for e in raw_events if (e.get("kind") or "") in allowed_kinds]

        total_events = len(raw_events)
        focus_event_id = _first_param(qs, "focusEventId")
        anchor_locator = _first_param(qs, "anchorLocator")
        focused_event_id: str | None = None
        if focus_event_id or anchor_locator:
            for idx_ev, ev in enumerate(raw_events):
                if focus_event_id and str(ev.get("event_id") or "") == focus_event_id:
                    focused_event_id = str(ev.get("event_id") or "")
                    offset = (idx_ev // limit) * limit if limit > 0 else 0
                    break
                if anchor_locator and anchor_locator in str(ev.get("locator") or ""):
                    focused_event_id = str(ev.get("event_id") or "")
                    offset = (idx_ev // limit) * limit if limit > 0 else 0
                    break

        sliced = raw_events[offset : offset + limit]
        events_out = [_camel_event(e, untruncated=False) for e in sliced]

        return {
            "root": {
                "rootId": meta["root_id"],
                "label": meta["label"],
                "repoName": meta["repo_name"],
                "source": meta["source"],
                "rootPath": meta["root_path"],
                "isFirstProof": bool(meta.get("is_first_proof")),
                "hasBoard": bool(meta.get("has_board")),
                "providers": list(s.get("providers") or []),
                "models": list(s.get("models") or []),
                "earliestTsUtc": s.get("earliest_ts_utc"),
                "latestTsUtc": s.get("latest_ts_utc") or meta.get("latest_mtime_utc"),
                "timestampInferenceUsed": bool(s.get("timestamp_inference_used", False)),
                "inferredLinksCount": int(s.get("inferred_links_count", 0)),
            },
            "summary": {
                "launchCount": int(s.get("launch_count", len(launches_out))),
                "attemptCount": int(s.get("attempt_count", len(attempts_out))),
                "providerSessionCount": int(s.get("provider_session_count", len(sessions_out))),
                "completedCount": int(s.get("completed_count", 0)),
                "timeoutCount": int(s.get("timeout_count", 0)),
                "errorCount": int(s.get("error_count", 0)),
                "rawEventLineCount": int(s.get("raw_event_line_count", 0)),
                "decodedEventCount": int(s.get("decoded_event_count", len(decoded.get("events") or []))),
                "thinkingCount": int(s.get("thinking_count", 0)),
                "thinkingChars": int(s.get("thinking_chars", 0)),
                "opaqueBlockCount": int(s.get("opaque_block_count", 0)),
                "boardMessageCount": int(s.get("board_message_count", 0)),
                "findingCount": int(s.get("finding_count", 0)),
                "verifiedFindingCount": int(s.get("verified_finding_count", 0)),
                "roundCount": int(s.get("round_count", 0)),
                "traceAnchorCount": int(s.get("trace_anchor_count", 0)),
                "quotedExcerptCount": int(s.get("quoted_excerpt_count", 0)),
            },
            "usageSummary": {
                "perLaunchReportedCostUsd": dict(u.get("per_launch_reported_cost_usd") or {}),
                "dedupedTotalCostUsd": u.get("deduped_total_cost_usd"),
                "sumLaunchReportedCostUsd": u.get("sum_launch_reported_cost_usd"),
                "hasCumulativeResumedCost": bool(u.get("has_cumulative_resumed_cost", False)),
                "dedupedDuplicateReports": int(u.get("deduped_duplicate_reports", 0)),
            },
            "launches": launches_out,
            "attempts": attempts_out,
            "providerSessions": sessions_out,
            "billingObservations": billing_out,
            "board": _camel_board(decoded.get("board")),
            "totalEvents": total_events,
            "limit": limit,
            "offset": offset,
            "focusedEventId": focused_event_id,
            "events": events_out,
            "queryMs": round((time.perf_counter() - t0) * 1000, 1),
        }

    def get_integrity(self, *, passthrough_running: bool | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()

        # 1. Protected invariants manifest (invariants.json)
        inv_exists = self.invariants_path.is_file()
        inv_raw: dict[str, Any] = {}
        if inv_exists:
            try:
                inv_raw = json.loads(self.invariants_path.read_text(encoding="utf-8"))
            except Exception:
                inv_raw = {}
        invariants_list = list(inv_raw.get("invariants") or [])
        enabled_invariants = sum(1 for x in invariants_list if x.get("enabled") is True)
        monitored_providers = list(inv_raw.get("monitoredProviders") or ["openai", "anthropic", "google"])

        # 2. Model Integrity Ledger (modelIntegrityLedger.jsonl)
        ledger_exists = self.ledger_path.is_file()
        ledger_entries: list[dict[str, Any]] = []
        if ledger_exists:
            for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    ledger_entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

        provider_labels = {"openai": "OpenAI", "anthropic": "Anthropic", "google": "Google"}
        provider_alerts: dict[str, dict[str, Any]] = {
            p: {
                "provider": p,
                "label": provider_labels.get(p, p.title()),
                "entryCount": 0,
                "caughtCutsCount": 0,
                "latestModel": None,
                "latestSessionId": None,
                "latestResolution": None,
                "status": "clean",
            }
            for p in monitored_providers
        }
        total_caught_cuts = 0
        for rec in ledger_entries:
            prov = str(rec.get("provider") or "unknown").lower()
            if prov not in provider_alerts:
                provider_alerts[prov] = {
                    "provider": prov,
                    "label": provider_labels.get(prov, prov.title()),
                    "entryCount": 0,
                    "caughtCutsCount": 0,
                    "latestModel": None,
                    "latestSessionId": None,
                    "latestResolution": None,
                    "status": "clean",
                }
            cuts = int(rec.get("caught_cuts_count") or len(rec.get("caught_cuts") or []))
            total_caught_cuts += cuts
            pa = provider_alerts[prov]
            pa["entryCount"] += 1
            pa["caughtCutsCount"] += cuts
            pa["latestModel"] = rec.get("model") or pa["latestModel"]
            pa["latestSessionId"] = rec.get("session_id") or pa["latestSessionId"]
            pa["latestResolution"] = rec.get("owner_reversal_status") or pa["latestResolution"]
            if cuts > 0:
                pa["status"] = "reversed" if rec.get("owner_reversal_status") == "reversed_by_owner_directive" else "alert"

        # 3. Phase 0 rescue archive manifest
        rescue_exists = self.rescue_manifest_path.is_file()
        rescue_summary: dict[str, Any] = {"exists": rescue_exists, "manifestPath": str(self.rescue_manifest_path)}
        if rescue_exists:
            try:
                rm = json.loads(self.rescue_manifest_path.read_text(encoding="utf-8"))
                rs = rm.get("summary") or {}
                m_mode = self.rescue_manifest_path.stat().st_mode & 0o777
                rescue_summary.update(
                    {
                        "snapshot": rm.get("snapshot") or "20261211_phase0Rescue",
                        "createdAtUtc": rm.get("createdAtUtc"),
                        "totalFiles": int(rs.get("totalFiles", 0)),
                        "totalBytes": int(rs.get("totalBytes", 0)),
                        "manifestLocked0444": m_mode == 0o444,
                        "sqliteBackupsVerified": int(rs.get("sqliteBackupsVerified", 0)),
                        "teamupRunRoots": int(rs.get("teamupRunRoots", 0)),
                        "teamupBoardsBackedUp": int(rs.get("teamupBoardsBackedUp", 0)),
                        "byCategory": rs.get("byCategory") or {},
                        "x10ReadOnlyChecks": rm.get("x10ReadOnlyChecks") or [],
                    }
                )
            except Exception as exc:
                rescue_summary["error"] = str(exc)

        # 4. Isolated Restore Verification Drill proof (lastRestoreDrill.json)
        drill_exists = self.restore_drill_path.is_file()
        drill_summary: dict[str, Any] = {"exists": drill_exists, "path": str(self.restore_drill_path)}
        if drill_exists:
            try:
                dr = json.loads(self.restore_drill_path.read_text(encoding="utf-8"))
                drill_summary.update(
                    {
                        "ok": bool(dr.get("ok")),
                        "status": dr.get("status") or "unknown",
                        "verifiedAtUtc": dr.get("verifiedAtUtc"),
                        "durationSeconds": dr.get("durationSeconds"),
                        "rescueSnapshot": dr.get("rescueSnapshot"),
                        "restoredFileCount": int(dr.get("restoredFileCount", 0)),
                        "restoredBytes": int(dr.get("restoredBytes", 0)),
                        "sha256VerifiedCount": int(dr.get("sha256VerifiedCount", 0)),
                        "sha256MismatchCount": int(dr.get("sha256MismatchCount", 0)),
                        "categoriesVerified": list(dr.get("categoriesVerified") or []),
                        "sqliteTotalExpected": int(dr.get("sqliteTotalExpected", 0)),
                        "sqliteIntegrityPassed": int(dr.get("sqliteIntegrityPassed", 0)),
                        "sqliteIntegrityFailed": int(dr.get("sqliteIntegrityFailed", 0)),
                        "sqliteBoardsRestored": int(dr.get("sqliteBoardsRestored", 0)),
                        "sqliteBoardFindingsTotal": int(dr.get("sqliteBoardFindingsTotal", 0)),
                        "sqliteBoardMessagesTotal": int(dr.get("sqliteBoardMessagesTotal", 0)),
                        "tempDirCleaned": bool(dr.get("tempDirCleaned", False)),
                        "firstProofReplay": dr.get("firstProofReplay"),
                    }
                )
            except Exception as exc:
                drill_summary["error"] = str(exc)

        # 5. Live Claude settings & Codex config
        claude_exists = self.claude_settings_path.is_file()
        cleanup_days: int | None = None
        show_thinking: bool | None = None
        if claude_exists:
            try:
                cs = json.loads(self.claude_settings_path.read_text(encoding="utf-8"))
                raw_cd = cs.get("cleanupPeriodDays")
                cleanup_days = int(raw_cd) if isinstance(raw_cd, (int, float)) else None
                raw_st = cs.get("showThinkingSummaries")
                show_thinking = bool(raw_st) if raw_st is not None else None
            except Exception:
                pass
        codex_summary_mode = _read_codex_reasoning_summary(self.codex_config_path)
        codex_cache = _inspect_codex_models_cache(self.codex_models_cache_path)

        # 6. LaunchAgent daily capture check
        launchd_info = _check_launchd_status(self.launchd_label, self.launchd_plist_path)

        # 7. Four-tier capture stack summary (truthful live runtime + catalog drift reporting)
        t1_status = "active" if passthrough_running is True else ("idle" if passthrough_running is False else "ready")
        t1_detail = (
            "Running on 127.0.0.1 via ANTHROPIC_BASE_URL / OPENAI_BASE_URL with intact upstream TLS"
            if passthrough_running is True
            else "Idle (enable via Live Teamup or --passthrough-url; ANTHROPIC_BASE_URL / OPENAI_BASE_URL with intact upstream TLS)"
        )
        t2_ok = show_thinking is True and codex_summary_mode == "detailed" and not codex_cache["catalogSummaryDrift"]
        t2_detail = f"Claude showThinkingSummaries ({show_thinking}), Codex model_reasoning_summary ({codex_summary_mode})"
        if codex_cache["catalogSummaryDrift"]:
            t2_detail += (
                f" (catalog drift: models_cache.json {codex_cache['clientVersion'] or 'unknown'} sets "
                f"default_reasoning_summary=none on {codex_cache['noneSummaryModelsCount']}/{codex_cache['totalModels']} models)"
            )
        four_tier_stack = [
            {
                "tier": "T1",
                "name": "Local API Pass-Through Logger",
                "endpoint": "127.0.0.1",
                "status": t1_status,
                "detail": t1_detail,
            },
            {
                "tier": "T2",
                "name": "Documented Streaming CLI + Full CoT",
                "status": "active" if t2_ok else "attention",
                "detail": t2_detail,
            },
            {
                "tier": "T3",
                "name": "Byte-Offset Tailing + Daily Capture",
                "status": "active" if launchd_info["loaded"] else "attention",
                "detail": f"launchd {launchd_info['label']} ({'loaded' if launchd_info['loaded'] else 'unloaded'}), 03:30 local",
            },
            {
                "tier": "T4",
                "name": "Immutable Raw Blob Vault",
                "status": "verified" if (rescue_summary.get("manifestLocked0444") and drill_summary.get("ok")) else "attention",
                "detail": (
                    f"{rescue_summary.get('totalFiles', 0):,} files locked 0444, "
                    f"{drill_summary.get('sqliteIntegrityPassed', 0)}/{drill_summary.get('sqliteTotalExpected', 0)} SQLite verified"
                ),
            },
        ]

        return {
            "invariants": {
                "exists": inv_exists,
                "path": str(self.invariants_path),
                "schemaVersion": inv_raw.get("schemaVersion"),
                "manifestId": inv_raw.get("manifestId"),
                "policyOwner": inv_raw.get("policyOwner"),
                "effectiveDate": inv_raw.get("effectiveDate"),
                "overrideFlag": inv_raw.get("overrideFlag"),
                "enabledCount": enabled_invariants,
                "totalCount": len(invariants_list),
                "protectedPathsCount": len(inv_raw.get("protectedPaths") or []),
                "requiredCaptureFlags": list(inv_raw.get("requiredCaptureFlags") or []),
                "items": invariants_list,
            },
            "ledger": {
                "exists": ledger_exists,
                "path": str(self.ledger_path),
                "totalEntries": len(ledger_entries),
                "totalCaughtCuts": total_caught_cuts,
                "byProvider": [provider_alerts[p] for p in provider_alerts],
                "entries": list(reversed(ledger_entries)),
            },
            "fourTierStack": four_tier_stack,
            "rescueArchive": rescue_summary,
            "restoreDrill": drill_summary,
            "claudeRetention": {
                "exists": claude_exists,
                "settingsPath": str(self.claude_settings_path),
                "cleanupPeriodDays": cleanup_days,
                "showThinkingSummaries": show_thinking,
                "retentionProtected": bool(cleanup_days is not None and cleanup_days >= 99999),
                "backupExists": self.claude_backup_path.is_file(),
                "backupPath": str(self.claude_backup_path),
            },
            "codexConfig": {
                "configPath": str(self.codex_config_path),
                "modelReasoningSummary": codex_summary_mode,
                "modelsCachePath": codex_cache["path"],
                "modelsCacheClientVersion": codex_cache["clientVersion"],
                "noneSummaryModelsCount": codex_cache["noneSummaryModelsCount"],
                "totalCatalogModels": codex_cache["totalModels"],
                "catalogSummaryDrift": codex_cache["catalogSummaryDrift"],
            },
            "launchd": launchd_info,
            "queryMs": round((time.perf_counter() - t0) * 1000, 1),
        }
