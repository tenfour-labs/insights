"""Deterministic report sorting (`sortReport`), tool repetition detection (`TaskRepetitionStore`),
and host-only Decision Card offer helpers for TF Insights.

Ported and adapted from Infinitary's `reportSort.ts`, `taskRepetitionStore.ts`, and
`bridgeActions.ts` (MIT License, Infinitary Labs) without prose-reading heuristics
or auto-killing legitimate reads.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

# Exact Infinitary thresholds (`taskRepetitionStore.ts:41-45`):
# 3 identical failing/unknown completions, or 10 identical working completions.
REPETITION_WAKE_AT: dict[str, int] = {
    "failed": 3,
    "unknown": 3,
    "worked": 10,
}


def _sha256_json(value: Any) -> str:
    raw = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def filter_bridge_action_ids(actions: list[dict[str, Any]]) -> list[str]:
    """Port of Infinitary's `bridgeActions.ts`: withhold any action carrying effect, until, or critique."""
    effect_ids = {
        str(a.get("id"))
        for a in (actions or [])
        if isinstance(a, dict) and a.get("id") and (a.get("effect") or a.get("until") or a.get("critique"))
    }
    declared: set[str] = set()
    out: list[str] = []
    for a in (actions or []):
        if not isinstance(a, dict):
            continue
        aid = str(a.get("id") or "")
        if not aid or aid in effect_ids or aid in declared:
            continue
        declared.add(aid)
        out.append(aid)
    return out


# ------------------------------------------------------------------ Deterministic sortReport


def sort_board_report(witnesses: dict[str, Any]) -> dict[str, Any]:
    """Sort one Teamup board state deterministically from typed witnesses (never reading prose).

    Priority order:
      1. `rule:outcome-unknown-intervention` -> human must inspect lost receipt
      2. `rule:blocking-decision`            -> open question/request or open P0/P1 finding
      3. `rule:unresolved-disagreement`      -> open veto or rejected finding
      4. `rule:repeated-failure`             -> TaskRepetitionStore threshold reached (3 fail / 10 ok)
      5. `rule:still-moving`                 -> active participants or queued turns continuing autonomously
      6. `rule:updates-ready`                -> unseen monotonic revision seq items waiting for review
      7. `rule:caught-up`                    -> nothing blocking, nothing moving, nothing unseen
    """
    outcome_unknown = int(witnesses.get("outcomeUnknownCount") or 0)
    blocking_count = int(witnesses.get("blockingCount") or 0)
    disagreement_count = int(witnesses.get("disagreementCount") or 0)
    repetition_count = int(witnesses.get("repetitionCount") or 0)
    running_participants = int(witnesses.get("runningParticipantsCount") or 0)
    queued_interventions = int(witnesses.get("queuedInterventionsCount") or 0)
    unseen_changes = int(witnesses.get("unseenChangesCount") or 0)

    continues = bool(running_participants > 0 or queued_interventions > 0)

    if outcome_unknown > 0:
        return {
            "rule": "rule:outcome-unknown-intervention",
            "whoseTurn": "human",
            "needsHumanNow": True,
            "continuesAutonomously": continues,
            "reason": f"{outcome_unknown} intervention(s) have unknown delivery outcome and require manual inspection.",
        }
    if blocking_count > 0:
        return {
            "rule": "rule:blocking-decision",
            "whoseTurn": "human",
            "needsHumanNow": True,
            "continuesAutonomously": continues,
            "reason": f"{blocking_count} blocking decision(s) or P0/P1 finding(s) wait on owner input.",
        }
    if disagreement_count > 0:
        return {
            "rule": "rule:unresolved-disagreement",
            "whoseTurn": "human",
            "needsHumanNow": True,
            "continuesAutonomously": continues,
            "reason": f"{disagreement_count} unresolved agent disagreement(s) remain on the board.",
        }
    if repetition_count > 0:
        return {
            "rule": "rule:repeated-failure",
            "whoseTurn": "human",
            "needsHumanNow": True,
            "continuesAutonomously": continues,
            "reason": f"{repetition_count} repeated tool completion loop(s) crossed threshold (3 fail / 10 ok).",
        }
    if continues:
        return {
            "rule": "rule:still-moving",
            "whoseTurn": "agent",
            "needsHumanNow": False,
            "continuesAutonomously": True,
            "reason": f"{running_participants} participant(s) active and {queued_interventions} queued turn(s) continuing autonomously.",
        }
    if unseen_changes > 0:
        return {
            "rule": "rule:updates-ready",
            "whoseTurn": "human",
            "needsHumanNow": False,
            "continuesAutonomously": False,
            "reason": f"{unseen_changes} unseen board revision(s) ready for quiet review.",
        }
    return {
        "rule": "rule:caught-up",
        "whoseTurn": "nobody",
        "needsHumanNow": False,
        "continuesAutonomously": False,
        "reason": "All caught up. No blocking decisions or unseen revisions.",
    }


def sort_session_witnesses(witnesses: dict[str, Any]) -> dict[str, Any]:
    """Deterministically sort one live session using typed witnesses (replaces heuristic return triggers)."""
    approval_pending = bool(witnesses.get("approvalPending"))
    repetition_count = int(witnesses.get("repetitionCount") or 0)
    term_state = str(witnesses.get("terminalAgentState") or "").strip().lower()
    session_state = str(witnesses.get("sessionState") or "").strip().lower()
    last_kind = str(witnesses.get("lastKind") or "").strip().lower()
    has_terminal = bool(witnesses.get("hasTerminal"))
    age_sec = float(witnesses.get("ageSec") or 0.0)
    has_blocking_board = bool(witnesses.get("hasBlockingBoard"))

    if approval_pending or term_state in ("blocked", "approval", "needs_approval", "needs_input"):
        return {
            "rule": "rule:captain-gate",
            "whoseTurn": "human",
            "needsHumanNow": True,
            "continuesAutonomously": False,
            "reason": "Session terminal is waiting on explicit approval or input.",
        }
    if has_blocking_board:
        return {
            "rule": "rule:blocking-decision",
            "whoseTurn": "human",
            "needsHumanNow": True,
            "continuesAutonomously": term_state in ("running", "working", "busy", "streaming"),
            "reason": "Linked Teamup board has an open blocking decision.",
        }
    if repetition_count > 0:
        return {
            "rule": "rule:repeated-failure",
            "whoseTurn": "human",
            "needsHumanNow": True,
            "continuesAutonomously": term_state in ("running", "working", "busy", "streaming"),
            "reason": f"{repetition_count} repeated identical tool completion streak(s) detected.",
        }
    # Moving witnesses: live terminal running or active tool/thinking stream within recent bound
    if term_state in ("running", "working", "busy", "streaming", "thinking") or (
        session_state == "live" and last_kind in ("thinking", "tool_call", "tool_result") and age_sec < 180.0
    ):
        return {
            "rule": "rule:still-moving",
            "whoseTurn": "agent",
            "needsHumanNow": False,
            "continuesAutonomously": True,
            "reason": "Agent is actively executing or streaming.",
        }
    # Completed assistant turn ready for human review/reply
    if (last_kind == "message" and session_state in ("live", "recent")) or (
        has_terminal and term_state in ("idle", "waiting", "ready") and age_sec <= 240 * 60
    ):
        return {
            "rule": "rule:answer-ready",
            "whoseTurn": "human",
            "needsHumanNow": True,
            "continuesAutonomously": False,
            "reason": "Assistant turn settled and is waiting for your reply.",
        }
    return {
        "rule": "rule:idle-quiet",
        "whoseTurn": "nobody",
        "needsHumanNow": False,
        "continuesAutonomously": False,
        "reason": "Session is quiet with no pending human action.",
    }


# ------------------------------------------------------------------ Repeated-failure evidence


class ToolRepetitionDetector:
    """In-memory deterministic port of Infinitary's `TaskRepetitionStore` (`3` failing / `10` working).

    Tracks consecutive identical `(operation_key, result_digest)` streaks per task/session,
    resets streaks when human guidance intervenes, and surfaces first/latest call links
    without ever killing a process or blocking legitimate reads.
    """

    def __init__(self, scope_id: str) -> None:
        self.scope_id = scope_id
        self._streaks: dict[str, dict[str, Any]] = {}
        self.notices: list[dict[str, Any]] = []
        self._seq = 0

    def note_guidance(self) -> None:
        """Human guidance resets active repetition streaks (taskRepetitionStore.ts:64-65)."""
        self._seq += 1
        self._streaks.clear()

    def observe_completion(
        self,
        *,
        operation_key: str,
        operation_preview: str,
        result_digest: str,
        tool_name: str,
        call_id: str,
        failed: bool | None,
        source: str,
        line_no: int | None = None,
        ts_utc: str | None = None,
        launch_name: str | None = None,
    ) -> dict[str, Any] | None:
        self._seq += 1
        prev = self._streaks.get(operation_key)
        same = prev is not None and prev["result"] == result_digest
        if same:
            entry = {
                "result": result_digest,
                "tool": tool_name,
                "preview": operation_preview,
                "count": int(prev["count"]) + 1,
                "first_source": prev["first_source"],
                "first_call": prev["first_call"],
                "first_line": prev["first_line"],
                "first_ts": prev["first_ts"],
                "first_launch": prev["first_launch"],
                "latest_source": source,
                "latest_call": call_id,
                "latest_line": line_no,
                "latest_ts": ts_utc,
                "latest_launch": launch_name,
                "notice_id": prev["notice_id"],
            }
        else:
            entry = {
                "result": result_digest,
                "tool": tool_name,
                "preview": operation_preview,
                "count": 1,
                "first_source": source,
                "first_call": call_id,
                "first_line": line_no,
                "first_ts": ts_utc,
                "first_launch": launch_name,
                "latest_source": source,
                "latest_call": call_id,
                "latest_line": line_no,
                "latest_ts": ts_utc,
                "latest_launch": launch_name,
                "notice_id": None,
            }

        outcome = "unknown" if failed is None else ("failed" if failed else "worked")
        threshold = REPETITION_WAKE_AT[outcome]
        emitted: dict[str, Any] | None = None
        if entry["count"] >= threshold and entry["notice_id"] is None:
            nid = "repetition:" + _sha256_json([self.scope_id, operation_key, entry["first_call"]])[:16]
            entry["notice_id"] = nid
            emitted = {
                "identity": nid,
                "scopeId": self.scope_id,
                "toolName": tool_name,
                "operationPreview": operation_preview[:160],
                "count": entry["count"],
                "threshold": threshold,
                "outcome": outcome,
                "first": {
                    "source": entry["first_source"],
                    "launchName": entry["first_launch"],
                    "callId": entry["first_call"],
                    "lineNo": entry["first_line"],
                    "tsUtc": entry["first_ts"],
                },
                "latest": {
                    "source": entry["latest_source"],
                    "launchName": entry["latest_launch"],
                    "callId": entry["latest_call"],
                    "lineNo": entry["latest_line"],
                    "tsUtc": entry["latest_ts"],
                },
            }
            self.notices.append(emitted)
        elif entry["notice_id"] is not None:
            # Update the existing notice's latest count and call link in place
            for n in self.notices:
                if n["identity"] == entry["notice_id"]:
                    n["count"] = entry["count"]
                    n["latest"] = {
                        "source": entry["latest_source"],
                        "launchName": entry["latest_launch"],
                        "callId": entry["latest_call"],
                        "lineNo": entry["latest_line"],
                        "tsUtc": entry["latest_ts"],
                    }
                    break
        self._streaks[operation_key] = entry
        return emitted


def _preview_tool_input(tool_name: str, inp: Any) -> str:
    if isinstance(inp, dict):
        for k in ("command", "cmd", "path", "file_path", "query", "url", "pattern"):
            val = inp.get(k)
            if isinstance(val, str) and val.strip():
                return f"{tool_name}: {val.strip()[:120]}"
    elif isinstance(inp, str) and inp.strip():
        return f"{tool_name}: {inp.strip()[:120]}"
    return tool_name


def scan_jsonl_repetitions(
    path: Path,
    *,
    scope_id: str,
    launch_name: str | None = None,
    max_tail_lines: int = 800,
    camera_safe: bool = False,
) -> list[dict[str, Any]]:
    """Scan a Claude, Codex, or Teamup JSONL transcript for repeated identical tool completions."""
    if not path.is_file():
        return []
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    start_idx = max(0, len(raw_lines) - max_tail_lines)
    detector = ToolRepetitionDetector(scope_id)
    pending_calls: dict[str, dict[str, Any]] = {}
    src_label = "[masked]" if camera_safe else path.name

    for offset, raw in enumerate(raw_lines[start_idx:]):
        line_no = start_idx + offset + 1
        s = raw.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        etype = str(obj.get("type") or "")
        ts_val = obj.get("timestamp") or obj.get("ts") or obj.get("ts_utc")
        ts_str = str(ts_val) if isinstance(ts_val, str) else None

        # 1. Claude / Anthropic stream-json & native transcripts
        msg = obj.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            role = str(msg.get("role") or etype).lower()
            has_tool_result = False
            for blk in msg["content"]:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "tool_use":
                    cid = str(blk.get("id") or f"L{line_no}")
                    tname = str(blk.get("name") or "tool")
                    inp = blk.get("input")
                    pending_calls[cid] = {
                        "tool": tname,
                        "op_key": _sha256_json([tname, inp]),
                        "preview": "[Camera Safe active]" if camera_safe else _preview_tool_input(tname, inp),
                    }
                elif btype == "tool_result":
                    has_tool_result = True
                    cid = str(blk.get("tool_use_id") or f"L{line_no}")
                    meta = pending_calls.pop(cid, None)
                    tname = meta["tool"] if meta else "tool_result"
                    op_key = meta["op_key"] if meta else _sha256_json([tname, cid])
                    preview = meta["preview"] if meta else tname
                    is_err = bool(blk.get("is_error"))
                    res_digest = _sha256_json([is_err, blk.get("content")])
                    detector.observe_completion(
                        operation_key=op_key,
                        operation_preview=preview,
                        result_digest=res_digest,
                        tool_name=tname,
                        call_id=cid,
                        failed=is_err,
                        source=src_label,
                        line_no=line_no,
                        ts_utc=ts_str,
                        launch_name=launch_name,
                    )
            if role == "user" and not has_tool_result:
                # Fresh human guidance resets streaks
                detector.note_guidance()
            continue

        if etype == "user" and isinstance(msg, dict) and isinstance(msg.get("content"), str):
            detector.note_guidance()
            continue

        # 2. Codex Teamup stdout JSONL (`item.completed`)
        if etype == "item.completed" and isinstance(obj.get("item"), dict):
            item = obj["item"]
            itype = str(item.get("type") or "")
            if itype in ("command_execution", "mcp_tool_call", "web_search", "file_change", "tool_call"):
                cid = str(item.get("id") or item.get("call_id") or f"codex_L{line_no}")
                tname = str(item.get("tool") or item.get("name") or itype)
                op_input = item.get("command") or item.get("arguments") or item.get("query") or item.get("changes")
                exit_code = item.get("exit_code")
                status = str(item.get("status") or "").lower()
                if isinstance(exit_code, int):
                    failed: bool | None = exit_code != 0
                elif status in ("failed", "error"):
                    failed = True
                elif status in ("completed", "ok", "success"):
                    failed = False
                else:
                    failed = None
                out_val = item.get("aggregated_output") or item.get("result") or item.get("output") or ""
                detector.observe_completion(
                    operation_key=_sha256_json([tname, op_input]),
                    operation_preview="[Camera Safe active]" if camera_safe else _preview_tool_input(tname, op_input),
                    result_digest=_sha256_json([failed, exit_code, out_val]),
                    tool_name=tname,
                    call_id=cid,
                    failed=failed,
                    source=src_label,
                    line_no=line_no,
                    ts_utc=ts_str,
                    launch_name=launch_name,
                )
            continue

        # 3. Codex native rollout JSONL (`response_item` function_call / function_call_output, `event_msg` user_message)
        if etype == "event_msg" and isinstance(obj.get("payload"), dict):
            if obj["payload"].get("type") == "user_message":
                detector.note_guidance()
            continue

        if etype == "response_item" and isinstance(obj.get("payload"), dict):
            pl = obj["payload"]
            ptype = str(pl.get("type") or "")
            if ptype in ("function_call", "custom_tool_call"):
                cid = str(pl.get("call_id") or pl.get("id") or f"fn_L{line_no}")
                tname = str(pl.get("name") or ptype)
                args_raw = pl.get("arguments") or pl.get("input") or ""
                pending_calls[cid] = {
                    "tool": tname,
                    "op_key": _sha256_json([tname, args_raw]),
                    "preview": "[Camera Safe active]" if camera_safe else _preview_tool_input(tname, args_raw),
                }
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                cid = str(pl.get("call_id") or f"fn_L{line_no}")
                meta = pending_calls.pop(cid, None)
                tname = meta["tool"] if meta else "tool_output"
                op_key = meta["op_key"] if meta else _sha256_json([tname, cid])
                preview = meta["preview"] if meta else tname
                out_raw = str(pl.get("output") or "")
                # Parse standard Codex shell exit code footer (`Process exited with code N`)
                failed_flag: bool | None = None
                if "Process exited with code 0" in out_raw or '"exit_code": 0' in out_raw:
                    failed_flag = False
                elif "Process exited with code " in out_raw or '"exit_code":' in out_raw or "Command failed" in out_raw:
                    failed_flag = True
                detector.observe_completion(
                    operation_key=op_key,
                    operation_preview=preview,
                    result_digest=_sha256_json([failed_flag, out_raw]),
                    tool_name=tname,
                    call_id=cid,
                    failed=failed_flag,
                    source=src_label,
                    line_no=line_no,
                    ts_utc=ts_str,
                    launch_name=launch_name,
                )

    return detector.notices


def scan_teamup_run_repetitions(teamup_dir: Path, *, camera_safe: bool = False) -> list[dict[str, Any]]:
    """Scan all launch event files under `<teamup_dir>/runs/` for repeated tool completion streaks."""
    runs_dir = teamup_dir / "runs"
    if not runs_dir.is_dir():
        return []
    notices: list[dict[str, Any]] = []
    for rdir in sorted(p for p in runs_dir.iterdir() if p.is_dir()):
        for fname in ("events.jsonl", "events-retry.jsonl"):
            fpath = rdir / fname
            if fpath.is_file():
                notices.extend(
                    scan_jsonl_repetitions(
                        fpath,
                        scope_id=f"{rdir.name}:{fname}",
                        launch_name=rdir.name,
                        camera_safe=camera_safe,
                    )
                )
    notices.sort(key=lambda n: (-int(n.get("count") or 0), str(n.get("identity") or "")))
    return notices


# ------------------------------------------------------------------ Host-only Decision Cards


def build_decision_cards(
    *,
    root_id: str,
    blocking_decisions: list[dict[str, Any]],
    disagreements: list[dict[str, Any]],
    repetitions: list[dict[str, Any]],
    revision_seq: int,
) -> list[dict[str, Any]]:
    """Construct host-only Decision Card descriptors with deterministic (lifecycleId, offerId) tokens.

    Every effect action (`close_question`, `defer_card`, `ack_repetition`) carries an explicit
    `effect` or `until` marker and is therefore withheld from `bridgeActionIds` via
    `filter_bridge_action_ids` (port of Infinitary's `bridgeActions.ts`).
    """
    cards: list[dict[str, Any]] = []

    for item in blocking_decisions[:5]:
        itype = str(item.get("type") or "decision")
        iid = str(item.get("id") or "")
        card_id = f"card:{itype}:{iid}"
        lifecycle_id = f"lc:{root_id}:{itype}:{iid}"
        offer_id = "off-" + _sha256_json([lifecycle_id, item.get("summary") or "", item.get("severity") or "", revision_seq])[:12]

        actions: list[dict[str, Any]] = [
            {"id": "open_trace", "label": "Open trace"},
        ]
        if itype == "open_message":
            actions.append({"id": "resolve_decision", "label": "Resolve", "effect": "close_question"})
        actions.append({"id": "defer_card", "label": "Defer", "until": "next_visit"})

        cards.append(
            {
                "cardId": card_id,
                "rootId": root_id,
                "kind": itype,
                "targetId": iid,
                "title": (
                    f"{item.get('severity')} {item.get('key')}"
                    if itype == "open_finding"
                    else (
                        f"Open {item.get('kind') or 'question'} from {item.get('sender') or 'agent'}"
                        if itype == "open_message"
                        else "Unknown intervention outcome"
                    )
                ),
                "summary": str(item.get("summary") or ""),
                "severity": str(item.get("severity") or ("P1" if itype == "outcome_unknown_intervention" else "decision")),
                "lifecycleId": lifecycle_id,
                "offerId": offer_id,
                "actions": actions,
                "bridgeActionIds": filter_bridge_action_ids(actions),
                "traceTarget": {
                    "rootId": root_id,
                    "launchId": item.get("launchId"),
                    "locator": item.get("locator") or item.get("location"),
                    "messageId": item.get("id") if itype == "open_message" else None,
                },
            }
        )

    for rep in repetitions[:3]:
        rid = str(rep.get("identity") or "")
        card_id = f"card:repetition:{rid}"
        lifecycle_id = f"lc:{root_id}:repetition:{rid}"
        offer_id = "off-" + _sha256_json([lifecycle_id, rep.get("count"), (rep.get("latest") or {}).get("callId")])[:12]
        actions = [
            {"id": "open_trace", "label": "Inspect latest call"},
            {"id": "defer_card", "label": "Defer", "until": "next_visit"},
        ]
        latest = rep.get("latest") or {}
        first = rep.get("first") or {}
        cards.append(
            {
                "cardId": card_id,
                "rootId": root_id,
                "kind": "repeated_tool",
                "targetId": rid,
                "title": f"{rep.get('count')}x {rep.get('outcome')} tool: {rep.get('toolName')}",
                "summary": str(rep.get("operationPreview") or ""),
                "severity": "P1" if rep.get("outcome") == "failed" else "warn",
                "lifecycleId": lifecycle_id,
                "offerId": offer_id,
                "actions": actions,
                "bridgeActionIds": filter_bridge_action_ids(actions),
                "traceTarget": {
                    "rootId": root_id,
                    "launchName": latest.get("launchName"),
                    "lineNo": latest.get("lineNo"),
                    "firstLineNo": first.get("lineNo"),
                    "callId": latest.get("callId"),
                    "firstCallId": first.get("callId"),
                },
            }
        )

    for dis in disagreements[:3]:
        dtype = str(dis.get("type") or "disagreement")
        did = str(dis.get("id") or "")
        card_id = f"card:{dtype}:{did}"
        lifecycle_id = f"lc:{root_id}:{dtype}:{did}"
        offer_id = "off-" + _sha256_json([lifecycle_id, dis.get("summary") or "", revision_seq])[:12]
        actions = [
            {"id": "open_trace", "label": "Open board & trace"},
            {"id": "defer_card", "label": "Defer", "until": "next_visit"},
        ]
        cards.append(
            {
                "cardId": card_id,
                "rootId": root_id,
                "kind": dtype,
                "targetId": did,
                "title": f"Disagreement ({dtype.replace('_', ' ')})",
                "summary": str(dis.get("summary") or ""),
                "severity": "disagreement",
                "lifecycleId": lifecycle_id,
                "offerId": offer_id,
                "actions": actions,
                "bridgeActionIds": filter_bridge_action_ids(actions),
                "traceTarget": {
                    "rootId": root_id,
                    "messageId": dis.get("id") if dtype == "veto" else None,
                    "findingKey": dis.get("key") if dtype == "rejected_finding" else None,
                },
            }
        )

    return cards
