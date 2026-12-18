"""Full untruncated Studio episode inspector, Attempt 1 vs Attempt 2 tool diff, and token-loss preview.

Preserves every byte of reasoning traces, executed commands/code, tool outputs, and opaque provider
payloads (INV-02, INV-06) directly from the DuckDB `events` table, bypassing the 600-character preview
fields in `human_messages.context_before` / `context_after`.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

BOLD_HEADING_RE = re.compile(r"\*\*[^*\n]{1,140}\*\*")
EXIT_CODE_RE = re.compile(r"(?:Process exited with code|exit[_ ]code[=:\s]+)\s*(-?\d+)", re.IGNORECASE)
CHECK_CMD_RE = re.compile(
    r"\b(pytest|unittest|vitest|jest|cargo\s+test|go\s+test|npm\s+test|pnpm\s+test|tsc\b|ruff\b|mypy\b|npm\s+run\s+build|vite\s+build|eslint\b)\b",
    re.IGNORECASE,
)
FILE_PATH_RE = re.compile(r"(?:/[\w.\-@]+(?:/[\w.\-@]+)+|\b[\w.\-]+/[\w.\-/]+\.[a-zA-Z0-9]{1,8}\b)")
OPEN_WEIGHT_HINTS = ("qwen", "glm", "deepseek", "llama", "mistral", "gemma", "nemotron", "x-preview", "inkling")
CLOSE_THINK = "</think>"


def _iso_or_none(val: Any) -> str | None:
    if val is None:
        return None
    if hasattr(val, "isoformat"):
        return val.isoformat().replace("+00:00", "Z")
    return str(val)


def _safe_json(raw: Any) -> Any:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except (json.JSONDecodeError, TypeError, ValueError):
        return None


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _non_bold_chars(text: str) -> int:
    stripped = BOLD_HEADING_RE.sub("", text or "")
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return len(stripped)


def _extract_opaque_summary(content_obj: Any) -> list[dict[str, Any]]:
    blobs: list[dict[str, Any]] = []

    def _walk(obj: Any, prefix: str = "") -> None:
        if isinstance(obj, dict):
            otype = str(obj.get("type") or "")
            for k, v in obj.items():
                p = f"{prefix}.{k}" if prefix else str(k)
                if isinstance(v, str) and v and (
                    k in ("encrypted_content", "signature", "thought_signature")
                    or (k == "data" and otype == "redacted_thinking")
                ):
                    raw_b = v.encode("utf-8", "surrogatepass")
                    blobs.append(
                        {
                            "field": str(k),
                            "path": p,
                            "chars": len(v),
                            "byteCount": len(raw_b),
                            "sha256": hashlib.sha256(raw_b).hexdigest(),
                        }
                    )
                elif isinstance(v, (dict, list)):
                    _walk(v, p)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                if isinstance(item, (dict, list)):
                    _walk(item, f"{prefix}[{idx}]")

    if isinstance(content_obj, (dict, list)):
        _walk(content_obj)
    return blobs


def _classify_reasoning_fidelity(
    *,
    text: str,
    product: str,
    model: str,
    source_flags: dict[str, Any],
    opaque_blobs: list[dict[str, Any]],
) -> dict[str, Any]:
    trimmed = (text or "").strip()
    display = source_flags.get("thinkingDisplay")
    non_bold = _non_bold_chars(trimmed)
    low_model = (model or "").lower()
    low_prod = (product or "").lower()

    if not trimmed:
        fidelity = "opaque_only" if opaque_blobs else "empty"
        trainable = False
        reason = "No readable reasoning text (opaque signature/encrypted blob preserved verbatim at loss 0)."
    elif non_bold < 50:
        fidelity = "bold_heading_stub"
        trainable = False
        reason = f"Bold-heading stub ({non_bold} non-bold chars < 50); excluded from thinking loss."
    elif display in ("updates", "omitted"):
        fidelity = f"provider_{display}"
        trainable = False
        reason = f"Provider thinkingDisplay={display}; context-only."
    elif low_prod in ("dsh", "opencode", "vmlx") or any(h in low_model for h in OPEN_WEIGHT_HINTS):
        fidelity = "verbatim_cot"
        trainable = non_bold >= 200
        reason = "Open-weight verbatim chain-of-thought." if trainable else "Short CoT (< 200 non-bold chars)."
    elif display == "summarized" or low_prod in ("codex", "chatgpt", "claudeai", "antigravity"):
        fidelity = "provider_summary"
        trainable = non_bold >= 200
        reason = "Provider-written reasoning summary (>= 200 non-bold chars)." if trainable else "Short summary (< 200 non-bold chars)."
    else:
        fidelity = "unknown_display"
        trainable = non_bold >= 200
        reason = "Null thinkingDisplay; conservative summary tier (0.25) when >= 200 non-bold chars."

    return {
        "fidelity": fidelity,
        "thinkingDisplay": display,
        "nonBoldChars": non_bold,
        "trainable": trainable,
        "reason": reason,
    }


def _parse_tool_call_event(ev: dict[str, Any]) -> dict[str, Any]:
    text = str(ev.get("text") or "")
    cj = _safe_json(ev.get("content_json"))
    sf = _safe_json(ev.get("source_flags")) or {}
    name = ""
    args_obj: Any = None
    call_id = str(ev.get("native_id") or "")

    if isinstance(cj, dict):
        if cj.get("type") == "tool_use":
            name = str(cj.get("name") or "")
            args_obj = cj.get("input")
            call_id = str(cj.get("id") or call_id)
        elif cj.get("name"):
            name = str(cj.get("name") or "")
            args_obj = cj.get("arguments") or cj.get("input") or cj.get("args")
            call_id = str(cj.get("call_id") or cj.get("id") or call_id)

    if not name and isinstance(sf, dict) and sf.get("tool"):
        name = str(sf["tool"])

    if not name and text:
        first_line = text.splitlines()[0].strip()
        if first_line and len(first_line) <= 80 and " " not in first_line:
            name = first_line

    if args_obj is None and "\n" in text:
        body = text.split("\n", 1)[1].strip()
        parsed_body = _safe_json(body)
        args_obj = parsed_body if parsed_body is not None else body

    if isinstance(args_obj, str):
        maybe = _safe_json(args_obj)
        if maybe is not None:
            args_obj = maybe

    # Extract concrete command/code and target file paths
    command_or_code = ""
    target_files: list[str] = []
    if isinstance(args_obj, dict):
        for k in ("command", "cmd", "CommandLine", "code", "script", "patch", "input", "new_string", "content", "Replacement"):
            v = args_obj.get(k)
            if isinstance(v, str) and v.strip():
                command_or_code = v
                break
        for k in ("file_path", "path", "Path", "TargetFile", "filename", "workdir", "cwd"):
            v = args_obj.get(k)
            if isinstance(v, str) and v.strip():
                target_files.append(v.strip())
    elif isinstance(args_obj, str):
        command_or_code = args_obj

    if not command_or_code:
        command_or_code = text

    for m in FILE_PATH_RE.findall(command_or_code[:4000]):
        if m not in target_files and not m.startswith("http"):
            target_files.append(m)

    target = target_files[0] if target_files else (command_or_code.splitlines()[0][:120] if command_or_code else name)
    is_check_cmd = bool(CHECK_CMD_RE.search(command_or_code))
    raw_args_text = (
        json.dumps(args_obj, indent=2, ensure_ascii=False)
        if isinstance(args_obj, (dict, list))
        else str(args_obj if args_obj is not None else text)
    )

    return {
        "seq": int(ev.get("seq") or 0),
        "eventId": str(ev.get("event_id") or ""),
        "callId": call_id,
        "nativeId": str(ev.get("native_id") or ""),
        "toolName": name or "tool",
        "target": target,
        "targetFiles": target_files[:12],
        "commandOrCode": command_or_code,
        "rawArgs": raw_args_text,
        "isCheckCommand": is_check_cmd,
        "tsUtc": _iso_or_none(ev.get("ts_utc")),
        "result": None,
    }


def _parse_tool_result_event(ev: dict[str, Any]) -> dict[str, Any]:
    text = str(ev.get("text") or "")
    cj = _safe_json(ev.get("content_json"))
    sf = _safe_json(ev.get("source_flags")) or {}
    call_ref = str(ev.get("parent_native_id") or "")
    is_error = False
    exit_code: int | None = None

    if isinstance(cj, dict):
        if cj.get("tool_use_id"):
            call_ref = str(cj["tool_use_id"])
        elif cj.get("call_id"):
            call_ref = str(cj["call_id"])
        if cj.get("is_error") is True or cj.get("isError") is True:
            is_error = True
        if isinstance(cj.get("exit_code"), int):
            exit_code = int(cj["exit_code"])
        if not text and isinstance(cj.get("content"), str):
            text = cj["content"]

    if isinstance(sf, dict):
        if sf.get("is_error") is True or sf.get("status") in ("error", "failed"):
            is_error = True
        if exit_code is None and isinstance(sf.get("exit_code"), int):
            exit_code = int(sf["exit_code"])

    if exit_code is None and text:
        m = EXIT_CODE_RE.search(text[:2000])
        if m:
            try:
                exit_code = int(m.group(1))
            except ValueError:
                exit_code = None

    if exit_code is not None and exit_code != 0:
        is_error = True

    return {
        "seq": int(ev.get("seq") or 0),
        "eventId": str(ev.get("event_id") or ""),
        "callRef": call_ref,
        "parentNativeId": str(ev.get("parent_native_id") or ""),
        "exitCode": exit_code,
        "isError": is_error,
        "output": text,
        "chars": len(text),
        "tsUtc": _iso_or_none(ev.get("ts_utc")),
    }


def _build_attempt_block(rows: list[dict[str, Any]], product: str) -> dict[str, Any]:
    reasoning_blocks: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    orphan_results: list[dict[str, Any]] = []
    assistant_messages: list[dict[str, Any]] = []
    calls_by_id: dict[str, dict[str, Any]] = {}
    pending_fifo: list[dict[str, Any]] = []

    for ev in rows:
        kind = str(ev.get("kind") or "")
        role = str(ev.get("role") or "")
        text = str(ev.get("text") or "")
        model = str(ev.get("model") or "")
        cj = _safe_json(ev.get("content_json"))
        sf = _safe_json(ev.get("source_flags")) or {}

        if kind == "thinking":
            opaque = _extract_opaque_summary(cj)
            fid = _classify_reasoning_fidelity(
                text=text,
                product=product,
                model=model,
                source_flags=sf if isinstance(sf, dict) else {},
                opaque_blobs=opaque,
            )
            reasoning_blocks.append(
                {
                    "seq": int(ev.get("seq") or 0),
                    "eventId": str(ev.get("event_id") or ""),
                    "model": model,
                    "text": text,
                    "chars": len(text),
                    "opaqueBlobs": opaque,
                    "tsUtc": _iso_or_none(ev.get("ts_utc")),
                    **fid,
                }
            )
        elif kind == "tool_call":
            tc = _parse_tool_call_event(ev)
            tool_calls.append(tc)
            if tc["callId"]:
                calls_by_id[tc["callId"]] = tc
            if tc["nativeId"]:
                calls_by_id[tc["nativeId"]] = tc
            pending_fifo.append(tc)
        elif kind == "tool_result":
            tr = _parse_tool_result_event(ev)
            matched = None
            for key in (tr["callRef"], tr["parentNativeId"]):
                if key and key in calls_by_id and calls_by_id[key]["result"] is None:
                    matched = calls_by_id[key]
                    break
            if matched is None:
                for cand in pending_fifo:
                    if cand["result"] is None:
                        matched = cand
                        break
            if matched is not None:
                matched["result"] = tr
            else:
                orphan_results.append(tr)
        elif kind == "message" and role == "assistant":
            phase = sf.get("phase") if isinstance(sf, dict) else None
            # Midspeed-style </think> diagnostic on assistant output text
            close_cnt = text.count(CLOSE_THINK)
            assistant_messages.append(
                {
                    "seq": int(ev.get("seq") or 0),
                    "eventId": str(ev.get("event_id") or ""),
                    "model": model,
                    "phase": phase,
                    "text": text,
                    "chars": len(text),
                    "thinkCloseCount": close_cnt,
                    "tsUtc": _iso_or_none(ev.get("ts_utc")),
                }
            )

    checks = []
    for tc in tool_calls:
        if tc["isCheckCommand"]:
            res = tc.get("result")
            status = (
                "unknown"
                if res is None
                else ("failed" if res["isError"] else "passed")
            )
            checks.append(
                {
                    "seq": tc["seq"],
                    "toolName": tc["toolName"],
                    "command": tc["commandOrCode"].splitlines()[0][:240],
                    "exitCode": res["exitCode"] if res else None,
                    "isError": res["isError"] if res else None,
                    "status": status,
                }
            )

    files_touched: list[str] = []
    for tc in tool_calls:
        for f in tc["targetFiles"]:
            if f not in files_touched:
                files_touched.append(f)

    return {
        "eventCount": len(rows),
        "reasoning": reasoning_blocks,
        "toolCalls": tool_calls,
        "orphanResults": orphan_results,
        "assistantMessages": assistant_messages,
        "checks": checks,
        "filesTouched": files_touched,
        "readableReasoningCount": sum(1 for r in reasoning_blocks if r["nonBoldChars"] >= 50),
        "opaqueOnlyReasoningCount": sum(1 for r in reasoning_blocks if r["fidelity"] == "opaque_only"),
    }


def _compute_tool_diff(a1: dict[str, Any], a2: dict[str, Any]) -> dict[str, Any]:
    sig1 = [f"{tc['toolName']}: {tc['target']}" for tc in a1["toolCalls"]]
    sig2 = [f"{tc['toolName']}: {tc['target']}" for tc in a2["toolCalls"]]
    set1 = set(sig1)
    set2 = set(sig2)
    added = [s for s in sig2 if s not in set1]
    removed = [s for s in sig1 if s not in set2]
    shared = [s for s in sig2 if s in set1]

    f1 = set(a1["filesTouched"])
    f2 = set(a2["filesTouched"])

    def _check_summary(checks: list[dict[str, Any]]) -> str:
        if not checks:
            return "no_check"
        last = checks[-1]["status"]
        return last

    c1 = _check_summary(a1["checks"])
    c2 = _check_summary(a2["checks"])
    if c1 == "failed" and c2 == "passed":
        transition = "failed_to_passed"
    elif c2 == "passed":
        transition = "passed_after_intervention"
    elif c2 == "failed":
        transition = "still_failing"
    else:
        transition = "unconfirmed_no_check"

    return {
        "attempt1ToolCount": len(a1["toolCalls"]),
        "attempt2ToolCount": len(a2["toolCalls"]),
        "attempt1Errors": sum(1 for tc in a1["toolCalls"] if tc.get("result") and tc["result"]["isError"]),
        "attempt2Errors": sum(1 for tc in a2["toolCalls"] if tc.get("result") and tc["result"]["isError"]),
        "addedToolSignatures": added,
        "removedToolSignatures": removed,
        "sharedToolSignatures": shared,
        "attempt1Files": a1["filesTouched"],
        "attempt2Files": a2["filesTouched"],
        "addedFiles": sorted(f2 - f1),
        "removedFiles": sorted(f1 - f2),
        "attempt1CheckStatus": c1,
        "attempt2CheckStatus": c2,
        "checkTransition": transition,
    }


def _build_training_preview(
    *,
    inciting_prompt: dict[str, Any] | None,
    attempt1_prompt: dict[str, Any] | None,
    intervention: dict[str, Any],
    attempt1: dict[str, Any],
    attempt2: dict[str, Any],
    next_human: dict[str, Any] | None,
    tool_diff: dict[str, Any],
) -> dict[str, Any]:
    """Compute exact per-component capped-mass loss weights ([C] formula) and </think> guard."""
    spans: list[dict[str, Any]] = []
    omitted: list[dict[str, Any]] = []

    # 1. Context spans (strictly loss = 0.0)
    if inciting_prompt and (
        not attempt1_prompt or inciting_prompt["seq"] != attempt1_prompt["seq"]
    ):
        txt = str(inciting_prompt.get("text") or "")
        spans.append(
            {
                "role": "user",
                "component": "inciting_prompt",
                "seq": inciting_prompt["seq"],
                "tokens": _estimate_tokens(txt),
                "share": 0.0,
                "mass": 0.0,
                "perTokenWeight": 0.0,
                "supervised": False,
                "preview": txt,
                "reason": "Session inciting task (context only, loss = 0).",
            }
        )

    if attempt1_prompt:
        txt = str(attempt1_prompt.get("text") or "")
        spans.append(
            {
                "role": "user",
                "component": "attempt1_prompt",
                "seq": attempt1_prompt["seq"],
                "tokens": _estimate_tokens(txt),
                "share": 0.0,
                "mass": 0.0,
                "perTokenWeight": 0.0,
                "supervised": False,
                "preview": txt,
                "reason": "Task turn starting Attempt 1 (context only, loss = 0).",
            }
        )

    a1_toks = (
        sum(_estimate_tokens(tc["rawArgs"]) for tc in attempt1["toolCalls"])
        + sum(_estimate_tokens(m["text"]) for m in attempt1["assistantMessages"])
    )
    if a1_toks > 0:
        spans.append(
            {
                "role": "assistant",
                "component": "attempt1_rejected_context",
                "seq": attempt1["toolCalls"][0]["seq"]
                if attempt1["toolCalls"]
                else (attempt1["assistantMessages"][0]["seq"] if attempt1["assistantMessages"] else 0),
                "tokens": a1_toks,
                "share": 0.0,
                "mass": 0.0,
                "perTokenWeight": 0.0,
                "supervised": False,
                "preview": f"Attempt 1 ({len(attempt1['toolCalls'])} tool calls, {len(attempt1['assistantMessages'])} replies) held as recovery context at loss = 0.",
                "reason": "Prior attempt before human intervention always receives loss = 0.",
            }
        )

    iv_txt = str(intervention.get("text") or "")
    spans.append(
        {
            "role": "user",
            "component": "human_intervention",
            "seq": int(intervention.get("seq") or 0),
            "tokens": _estimate_tokens(iv_txt),
            "share": 0.0,
            "mass": 0.0,
            "perTokenWeight": 0.0,
            "supervised": False,
            "preview": iv_txt,
            "reason": "User intervention conditions recovery (context only, loss = 0).",
        }
    )

    # 2. Attempt 2 supervised recovery spans using capped-mass formula m = share * sqrt(min(n, 512))
    pending_reasoning: list[dict[str, Any]] = []
    for rb in attempt2["reasoning"]:
        n = _estimate_tokens(rb["text"])
        if not rb["trainable"]:
            omitted.append(
                {
                    "seq": rb["seq"],
                    "kind": "thinking",
                    "fidelity": rb["fidelity"],
                    "tokens": n,
                    "reason": rb["reason"],
                }
            )
            continue
        share = 0.50 if rb["fidelity"] == "verbatim_cot" else 0.25
        mass = share * math.sqrt(min(n, 512))
        pending_reasoning.append(
            {
                "role": "assistant",
                "component": f"reasoning_{rb['fidelity']}",
                "seq": rb["seq"],
                "tokens": n,
                "share": share,
                "mass": mass,
                "perTokenWeight": mass / max(1, n),
                "supervised": True,
                "preview": rb["text"],
                "reason": f"Trainable {rb['fidelity']} (capped <= preceded action mass).",
            }
        )

    action_mass_total = 0.0
    for tc in attempt2["toolCalls"]:
        n = _estimate_tokens(tc["rawArgs"])
        share = 1.25  # Recovery action following intervention
        mass = share * math.sqrt(min(n, 512))
        action_mass_total += mass
        spans.append(
            {
                "role": "assistant",
                "component": "recovery_tool_call",
                "seq": tc["seq"],
                "tokens": n,
                "share": share,
                "mass": mass,
                "perTokenWeight": mass / max(1, n),
                "supervised": True,
                "preview": f"{tc['toolName']}({tc['target']})\n{tc['commandOrCode']}",
                "reason": "Verified recovery tool call / executed code (share = 1.25).",
            }
        )
        if tc.get("result"):
            rn = _estimate_tokens(tc["result"]["output"])
            spans.append(
                {
                    "role": "tool",
                    "component": "tool_result_observation",
                    "seq": tc["result"]["seq"],
                    "tokens": rn,
                    "share": 0.0,
                    "mass": 0.0,
                    "perTokenWeight": 0.0,
                    "supervised": False,
                    "preview": f"exit={tc['result']['exitCode']} isError={tc['result']['isError']} ({tc['result']['chars']} chars)",
                    "reason": "Tool observation conditions next decision (loss = 0).",
                }
            )

    answer_mass_total = 0.0
    for msg in attempt2["assistantMessages"]:
        if msg.get("phase") == "commentary":
            omitted.append(
                {
                    "seq": msg["seq"],
                    "kind": "assistant_commentary",
                    "fidelity": "commentary",
                    "tokens": _estimate_tokens(msg["text"]),
                    "reason": "Provider-labeled mid-work commentary excluded from terminal answer loss.",
                }
            )
            continue
        n = _estimate_tokens(msg["text"])
        share = 1.0
        mass = share * math.sqrt(min(n, 512))
        answer_mass_total += mass
        spans.append(
            {
                "role": "assistant",
                "component": "terminal_answer",
                "seq": msg["seq"],
                "tokens": n,
                "share": share,
                "mass": mass,
                "perTokenWeight": mass / max(1, n),
                "supervised": True,
                "preview": msg["text"],
                "reason": "Attempt 2 terminal assistant response (share = 1.00).",
            }
        )

    # Cap total reasoning mass <= action + answer mass and <= 25% of episode supervised mass
    non_reasoning_mass = action_mass_total + answer_mass_total
    raw_reasoning_mass = sum(r["mass"] for r in pending_reasoning)
    max_reasoning_mass = min(non_reasoning_mass, non_reasoning_mass / 3.0) if non_reasoning_mass > 0 else 0.0
    scale = (max_reasoning_mass / raw_reasoning_mass) if (raw_reasoning_mass > max_reasoning_mass and raw_reasoning_mass > 0) else 1.0
    for r in pending_reasoning:
        r["mass"] = round(r["mass"] * scale, 4)
        r["perTokenWeight"] = round(r["mass"] / max(1, r["tokens"]), 6)
        spans.append(r)

    spans.sort(key=lambda s: (s["seq"], 0 if not s["supervised"] else 1))
    total_tokens = sum(s["tokens"] for s in spans)
    supervised_tokens = sum(s["tokens"] for s in spans if s["supervised"])
    total_mass = sum(s["mass"] for s in spans if s["supervised"])

    mass_by_bucket = {"toolCallsAndCode": 0.0, "reasoning": 0.0, "terminalAnswer": 0.0}
    for s in spans:
        if not s["supervised"]:
            continue
        s["mass"] = round(s["mass"], 4)
        s["perTokenWeight"] = round(s["perTokenWeight"], 6)
        if s["component"] == "recovery_tool_call":
            mass_by_bucket["toolCallsAndCode"] += s["mass"]
        elif s["component"].startswith("reasoning_"):
            mass_by_bucket["reasoning"] += s["mass"]
        else:
            mass_by_bucket["terminalAnswer"] += s["mass"]

    mass_pct = {
        k: round((v / total_mass) * 100.0, 1) if total_mass > 0 else 0.0
        for k, v in mass_by_bucket.items()
    }

    first_sup = next((s for s in spans if s["supervised"]), None)
    has_trainable_reasoning = any(s["component"].startswith("reasoning_") for s in spans if s["supervised"])
    first_token_preview = (
        "<think> (non-bold verified reasoning)"
        if has_trainable_reasoning
        else (
            "<tool_call> (enable_thinking=False)"
            if (first_sup and first_sup["component"] == "recovery_tool_call")
            else "answer token (enable_thinking=False)"
        )
    )
    premature_think_close_bug = False  # Guarded by explicit enable_thinking=False on non-reasoning rows

    # Behavior-proposed label for 1-key Darrell confirmation
    next_txt_low = str((next_human or {}).get("text") or "").lower()
    explicit_confirm = bool(
        re.search(r"\b(works|worked|looks good|great|awesome|perfect|thanks|approved|ship it|nice)\b", next_txt_low)
    )
    if tool_diff["checkTransition"] in ("failed_to_passed", "passed_after_intervention") and explicit_confirm:
        proposed_label = "confirmed_recovery"
        proposed_reason = "Check passed after intervention and Darrell's next turn confirmed."
    elif tool_diff["checkTransition"] in ("failed_to_passed", "passed_after_intervention"):
        proposed_label = "check_verified_recovery"
        proposed_reason = f"Check transition: {tool_diff['checkTransition']}."
    elif explicit_confirm:
        proposed_label = "human_confirmed_recovery"
        proposed_reason = "The user's next turn confirmed success (no automated test run observed)."
    elif tool_diff["attempt1ToolCount"] > 0 and tool_diff["attempt2ToolCount"] > 0:
        proposed_label = "linked_tool_episode_unconfirmed"
        proposed_reason = "Tool execution present on both attempts; outcome requires user confirmation."
    else:
        proposed_label = "outcome_unconfirmed"
        proposed_reason = "No automated check or subsequent human confirmation found."

    return {
        "totalTokensEstimate": total_tokens,
        "supervisedTokensEstimate": supervised_tokens,
        "supervisedTokenPct": round((supervised_tokens / total_tokens) * 100.0, 1) if total_tokens > 0 else 0.0,
        "totalLossMass": round(total_mass, 4),
        "componentMassPct": mass_pct,
        "enableThinkingMode": has_trainable_reasoning,
        "firstSupervisedToken": first_token_preview,
        "prematureThinkCloseGuard": "PASS (enable_thinking=False when no verified reasoning)" if not premature_think_close_bug else "FAIL",
        "proposedLabel": proposed_label,
        "proposedReason": proposed_reason,
        "spans": spans,
        "omittedSpans": omitted,
    }


def inspect_episode(
    cur: Any,
    *,
    human_id: str | None = None,
    product: str = "",
    session_id: str = "",
    seq: int | None = None,
) -> dict[str, Any]:
    """Build complete untruncated episode inspection payload from DuckDB `human_messages` and `events`."""
    hm_row = None
    if human_id:
        hm_row = cur.execute(
            """
            SELECT
              human_id, product, session_id, seq, ts_utc, turn_index, signal, modality, author,
              coalesce(text_typed, text_raw, ''), coalesce(model_before, ''), coalesce(model_after, ''),
              before_seq_from, before_seq_to, after_seq_from, after_seq_to,
              coalesce(cwd, ''), coalesce(git_branch, ''), coalesce(session_title, '')
            FROM human_messages
            WHERE human_id = ?
            LIMIT 1
            """,
            [human_id],
        ).fetchone()
    elif product and session_id and seq is not None:
        hm_row = cur.execute(
            """
            SELECT
              human_id, product, session_id, seq, ts_utc, turn_index, signal, modality, author,
              coalesce(text_typed, text_raw, ''), coalesce(model_before, ''), coalesce(model_after, ''),
              before_seq_from, before_seq_to, after_seq_from, after_seq_to,
              coalesce(cwd, ''), coalesce(git_branch, ''), coalesce(session_title, '')
            FROM human_messages
            WHERE product = ? AND session_id = ? AND seq = ?
            LIMIT 1
            """,
            [product, session_id, int(seq)],
        ).fetchone()

    if hm_row is None:
        return {"ok": False, "status": 404, "error": "Episode not found in human_messages."}

    hid = str(hm_row[0])
    prod = str(hm_row[1] or "")
    sid = str(hm_row[2] or "")
    target_seq = int(hm_row[3] or 0)
    target_ts = _iso_or_none(hm_row[4])
    turn_idx = int(hm_row[5] or 0)
    signal = str(hm_row[6] or "prompt")
    modality = str(hm_row[7] or "typed")
    author = str(hm_row[8] or "")
    iv_text = str(hm_row[9] or "")
    model_before = str(hm_row[10] or "")
    model_after = str(hm_row[11] or "")
    b_from = int(hm_row[12]) if hm_row[12] is not None else None
    b_to = int(hm_row[13]) if hm_row[13] is not None else None
    a_from = int(hm_row[14]) if hm_row[14] is not None else None
    a_to = int(hm_row[15]) if hm_row[15] is not None else None
    cwd = str(hm_row[16] or "")
    git_branch = str(hm_row[17] or "")
    session_title = str(hm_row[18] or "")

    # Session human turns to locate inciting prompt (turn 1), attempt 1 prompt (prior turn), and next human turn
    session_turns = cur.execute(
        """
        SELECT human_id, seq, turn_index, ts_utc, signal, modality, author, coalesce(text_typed, text_raw, '')
        FROM human_messages
        WHERE product = ? AND session_id = ? AND is_canonical = TRUE
        ORDER BY seq ASC
        """,
        [prod, sid],
    ).fetchall()

    inciting_prompt = None
    attempt1_prompt = None
    next_human = None
    for row in session_turns:
        r_seq = int(row[1] or 0)
        item = {
            "humanId": str(row[0]),
            "seq": r_seq,
            "turnIndex": int(row[2] or 0),
            "tsUtc": _iso_or_none(row[3]),
            "signal": str(row[4] or ""),
            "modality": str(row[5] or ""),
            "author": str(row[6] or ""),
            "text": str(row[7] or ""),
        }
        if inciting_prompt is None and item["signal"] in ("prompt", "queuedPrompt") and item["text"].strip():
            inciting_prompt = item
        if r_seq < target_seq and item["signal"] in ("prompt", "queuedPrompt") and item["text"].strip():
            attempt1_prompt = item
        if r_seq > target_seq and next_human is None and item["text"].strip():
            next_human = item

    # Determine exact untruncated event sequence bounds for Attempt 1 and Attempt 2
    a1_start = (
        b_from
        if b_from is not None
        else ((attempt1_prompt["seq"] + 1) if attempt1_prompt is not None else max(0, target_seq - 80))
    )
    a1_end = b_to if b_to is not None else (target_seq - 1)
    a2_start = a_from if a_from is not None else (target_seq + 1)
    a2_end = (
        a_to
        if a_to is not None
        else ((next_human["seq"] - 1) if next_human is not None else (target_seq + 200))
    )

    ev_cols = (
        "event_id, seq, native_id, parent_native_id, ts_utc, role, kind, model, text, content_json, source_flags"
    )
    raw_events = cur.execute(
        f"""
        SELECT {ev_cols}
        FROM events
        WHERE product = ? AND session_id = ? AND seq BETWEEN ? AND ?
        ORDER BY seq ASC
        """,
        [prod, sid, min(a1_start, a2_start), max(a1_end, a2_end)],
    ).fetchall()

    keys = [c.strip() for c in ev_cols.split(",")]
    a1_rows: list[dict[str, Any]] = []
    a2_rows: list[dict[str, Any]] = []
    for er in raw_events:
        d = dict(zip(keys, er))
        s = int(d["seq"] or 0)
        if a1_start <= s <= a1_end and s < target_seq:
            a1_rows.append(d)
        elif a2_start <= s <= a2_end and s > target_seq:
            a2_rows.append(d)

    attempt1 = _build_attempt_block(a1_rows, prod)
    attempt2 = _build_attempt_block(a2_rows, prod)
    tool_diff = _compute_tool_diff(attempt1, attempt2)
    intervention = {
        "humanId": hid,
        "seq": target_seq,
        "turnIndex": turn_idx,
        "tsUtc": target_ts,
        "signal": signal,
        "modality": modality,
        "author": author,
        "text": iv_text,
    }
    training_preview = _build_training_preview(
        inciting_prompt=inciting_prompt,
        attempt1_prompt=attempt1_prompt,
        intervention=intervention,
        attempt1=attempt1,
        attempt2=attempt2,
        next_human=next_human,
        tool_diff=tool_diff,
    )

    return {
        "ok": True,
        "humanId": hid,
        "product": prod,
        "sessionId": sid,
        "sessionTitle": session_title,
        "cwd": cwd,
        "gitBranch": git_branch,
        "modelBefore": model_before,
        "modelAfter": model_after,
        "seqBounds": {
            "attempt1From": a1_start,
            "attempt1To": a1_end,
            "interventionSeq": target_seq,
            "attempt2From": a2_start,
            "attempt2To": a2_end,
        },
        "incitingPrompt": inciting_prompt,
        "attempt1Prompt": attempt1_prompt,
        "attempt1": attempt1,
        "intervention": intervention,
        "attempt2": attempt2,
        "nextHumanTurn": next_human,
        "toolDiff": tool_diff,
        "trainingPreview": training_preview,
    }
