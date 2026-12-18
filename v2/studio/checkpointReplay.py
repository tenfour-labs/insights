"""Local checkpoint replay harness for Phase 5/6 Post-Training Studio.

Adapted from Infinitary Labs (MIT License, docs/replay-harness.md and
docs/local-orchestrator.md) for TenFour Insights:
  - Replays recorded decision points (DecisionCapture sidecars, graded
    correction episodes, and benchmarkV1 holdout items) against a local
    loopback endpoint (Ollama /api/chat or local OpenAI-compatible
    /v1/chat/completions such as mlx_lm.server).
  - Enforces loopback-only endpoints (127.0.0.1 / localhost / [::1]) so local
    traces never silently leave the machine.
  - Strictly enforces truncate=False and shift=False so context overflow fails
    visibly instead of silently truncating prompts or shifting KV caches.
  - Preserves model reasoning/thinking traces verbatim without truncation
    (INV-01 / INV-04).
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

STUDIO_DIR = Path(__file__).resolve().parent
V2_ROOT = STUDIO_DIR.parent
for _p in (V2_ROOT, V2_ROOT / "benchmark", V2_ROOT / "studio"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import evalBenchmark  # noqa: E402
import prepareBenchmark  # noqa: E402

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
OVERFLOW_ERROR_TOKENS = (
    "context length",
    "context window",
    "too many tokens",
    "maximum context",
    "prompt too long",
    "exceeds context",
    "truncate",
    "overflow",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_loopback_endpoint(raw_url: str) -> str:
    """Validate that a local checkpoint endpoint targets strictly loopback HTTP."""
    url = str(raw_url or "").strip()
    if not url:
        raise ValueError("Local checkpoint endpoint URL is required.")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported scheme '{parsed.scheme}'; expected http://127.0.0.1:<port>/...")
    host = (parsed.hostname or "").strip().lower()
    if host not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Refused non-loopback checkpoint endpoint host '{host}'. "
            "Local checkpoint replay only permits 127.0.0.1, localhost, or [::1]."
        )
    return url


def _is_ollama_chat_endpoint(url: str) -> bool:
    path = (urlparse(url).path or "").rstrip("/").lower()
    return path.endswith("/api/chat") or path.endswith("/api/generate")


def build_local_chat_payload(
    *,
    endpoint_url: str,
    model_name: str,
    messages: list[dict[str, str]],
    temperature: float = 0.0,
    num_ctx: int | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Build a request body with explicit truncate=False and shift=False enforcement."""
    if _is_ollama_chat_endpoint(endpoint_url):
        options: dict[str, Any] = {
            "temperature": float(temperature),
            "truncate": False,
            "shift": False,
        }
        if num_ctx is not None and int(num_ctx) > 0:
            options["num_ctx"] = int(num_ctx)
        if max_tokens is not None and int(max_tokens) > 0:
            options["num_predict"] = int(max_tokens)
        return {
            "model": model_name,
            "messages": messages,
            "stream": False,
            "truncate": False,
            "shift": False,
            "options": options,
        }

    # OpenAI-compatible local server (mlx_lm.server, Ollama /v1/chat/completions, llama.cpp server)
    payload: dict[str, Any] = {
        "model": model_name,
        "messages": messages,
        "stream": False,
        "temperature": float(temperature),
        "truncate": False,
        "shift": False,
        "options": {"truncate": False, "shift": False},
    }
    if max_tokens is not None and int(max_tokens) > 0:
        payload["max_tokens"] = int(max_tokens)
    if num_ctx is not None and int(num_ctx) > 0:
        payload["options"]["num_ctx"] = int(num_ctx)
    return payload


def _extract_reasoning_and_content(data: dict[str, Any]) -> tuple[str, str, str | None, dict[str, Any]]:
    """Extract assistant content and verbatim reasoning/thinking without stripping."""
    content = ""
    reasoning = ""
    finish_reason: str | None = None
    usage: dict[str, Any] = {}

    if isinstance(data.get("message"), dict):
        # Ollama /api/chat response
        msg = data["message"]
        content = str(msg.get("content") or "")
        reasoning = str(msg.get("thinking") or msg.get("reasoning") or msg.get("reasoning_content") or "")
        finish_reason = str(data.get("done_reason") or ("stop" if data.get("done") else "")) or None
        usage = {
            "promptTokens": data.get("prompt_eval_count"),
            "completionTokens": data.get("eval_count"),
        }
    elif isinstance(data.get("choices"), list) and data["choices"]:
        # OpenAI-compatible /v1/chat/completions response
        ch = data["choices"][0] if isinstance(data["choices"][0], dict) else {}
        msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
        content = str(msg.get("content") or ch.get("text") or "")
        reasoning = str(
            msg.get("reasoning_content")
            or msg.get("reasoning")
            or msg.get("thinking")
            or ""
        )
        finish_reason = str(ch.get("finish_reason") or "") or None
        u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        usage = {
            "promptTokens": u.get("prompt_tokens"),
            "completionTokens": u.get("completion_tokens"),
            "totalTokens": u.get("total_tokens"),
        }
    elif isinstance(data.get("response"), str):
        content = str(data.get("response") or "")
        reasoning = str(data.get("thinking") or "")
        finish_reason = str(data.get("done_reason") or "") or None

    return content, reasoning, finish_reason, usage


def call_local_checkpoint(
    *,
    endpoint_url: str,
    model_name: str,
    messages: list[dict[str, str]],
    timeout: float = 45.0,
    temperature: float = 0.0,
    num_ctx: int | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Send one replay prompt to a loopback local model endpoint with truncate=False, shift=False."""
    valid_url = validate_loopback_endpoint(endpoint_url)
    payload = build_local_chat_payload(
        endpoint_url=valid_url,
        model_name=model_name,
        messages=messages,
        temperature=temperature,
        num_ctx=num_ctx,
        max_tokens=max_tokens,
    )
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        valid_url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
            raise urllib.error.HTTPError(
                newurl, code, f"Refusing HTTP redirect during loopback checkpoint replay ({code} -> {newurl})", headers, fp
            )

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    t0 = time.perf_counter()
    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            raw_bytes = resp.read()
            http_status = int(getattr(resp, "status", 200))
    except urllib.error.HTTPError as exc:
        elapsed = round(time.perf_counter() - t0, 3)
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = str(exc)
        finally:
            try:
                exc.close()
            except Exception:
                pass
        low = err_body.lower()
        is_overflow = exc.code in (400, 413, 422) and any(tok in low for tok in OVERFLOW_ERROR_TOKENS)
        return {
            "ok": False,
            "status": "context_overflow" if is_overflow else "http_error",
            "httpStatus": int(exc.code),
            "overflowDetected": is_overflow,
            "latencySec": elapsed,
            "error": err_body[:600] or f"HTTP {exc.code}",
            "output": "",
            "reasoning": "",
            "finishReason": "context_overflow" if is_overflow else None,
            "usage": {},
            "requestPayload": payload,
        }
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        elapsed = round(time.perf_counter() - t0, 3)
        return {
            "ok": False,
            "status": "connection_error",
            "httpStatus": None,
            "overflowDetected": False,
            "latencySec": elapsed,
            "error": str(exc),
            "output": "",
            "reasoning": "",
            "finishReason": None,
            "usage": {},
            "requestPayload": payload,
        }

    elapsed = round(time.perf_counter() - t0, 3)
    try:
        parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "status": "decode_error",
            "httpStatus": http_status,
            "overflowDetected": False,
            "latencySec": elapsed,
            "error": f"Invalid JSON from local endpoint: {exc}",
            "output": "",
            "reasoning": "",
            "finishReason": None,
            "usage": {},
            "requestPayload": payload,
        }

    content, reasoning, finish_reason, usage = _extract_reasoning_and_content(parsed)
    err_field = str(parsed.get("error") or "")
    low_err = err_field.lower()
    overflow_flag = (
        bool(parsed.get("truncated"))
        or bool(parsed.get("overflow"))
        or (finish_reason or "").lower() in ("length", "context_overflow")
        or any(tok in low_err for tok in OVERFLOW_ERROR_TOKENS)
    )
    if overflow_flag:
        return {
            "ok": False,
            "status": "context_overflow",
            "httpStatus": http_status,
            "overflowDetected": True,
            "latencySec": elapsed,
            "error": err_field or f"Context overflow detected (finish_reason={finish_reason}); truncate=False and shift=False rejected silent truncation.",
            "output": content,
            "reasoning": reasoning,
            "rawResponse": parsed,
            "finishReason": finish_reason or "length",
            "usage": usage,
            "requestPayload": payload,
        }
    if err_field:
        return {
            "ok": False,
            "status": "endpoint_error",
            "httpStatus": http_status,
            "overflowDetected": False,
            "latencySec": elapsed,
            "error": err_field[:600],
            "output": content,
            "reasoning": reasoning,
            "rawResponse": parsed,
            "finishReason": finish_reason,
            "usage": usage,
            "requestPayload": payload,
        }

    return {
        "ok": True,
        "status": "ok",
        "httpStatus": http_status,
        "overflowDetected": False,
        "latencySec": elapsed,
        "error": None,
        "output": content,
        "reasoning": reasoning,
        "rawResponse": parsed,
        "finishReason": finish_reason or "stop",
        "usage": usage,
        "requestPayload": payload,
    }


def _discover_decision_capture_cases(boards_root: Path, limit: int = 10) -> list[dict[str, Any]]:
    """Load recorded DecisionCapture sidecars alongside their exact prompt.md bytes."""
    root = Path(boards_root)
    if not root.is_dir():
        return []
    candidates: list[Path] = []
    direct_runs = root / ".teamup" / "runs"
    if direct_runs.is_dir():
        candidates.extend(direct_runs.glob("*/decisionCapture.json"))
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        rdir = child / ".teamup" / "runs"
        if rdir.is_dir():
            candidates.extend(rdir.glob("*/decisionCapture.json"))

    candidates.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
    cases: list[dict[str, Any]] = []
    for dc_path in candidates:
        if len(cases) >= limit:
            break
        try:
            doc = json.loads(dc_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        served = doc.get("served") or {}
        ident = doc.get("identity") or {}
        outcomes = doc.get("outcomes") or {}
        run_dir_resolved = dc_path.parent.resolve()
        prompt_file = (run_dir_resolved / str(served.get("prompt_file") or "prompt.md")).resolve()
        if not prompt_file.is_relative_to(run_dir_resolved) or not prompt_file.is_file():
            continue
        prompt_bytes = prompt_file.read_bytes()
        actual_sha = hashlib.sha256(prompt_bytes).hexdigest()
        expected_sha = str(served.get("prompt_sha256") or "")
        prompt_text = prompt_bytes.decode("utf-8", errors="replace")
        reply_file = dc_path.parent / "reply.md"
        ref_reply = reply_file.read_text(encoding="utf-8", errors="replace") if reply_file.is_file() else ""
        cases.append(
            {
                "caseId": str(doc.get("decision_id") or ident.get("launch_id") or dc_path.parent.name),
                "sourceKind": "decision_capture",
                "promptSha256": actual_sha,
                "promptShaVerified": (not expected_sha) or (actual_sha == expected_sha),
                "messages": [
                    {"role": "system", "content": prepareBenchmark.WORK_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt_text},
                ],
                "promptPreview": prompt_text[:220],
                "expectedVerdict": outcomes.get("verdict"),
                "referenceOutput": ref_reply,
                "originAgent": ident.get("agent"),
                "originModel": (doc.get("execution") or {}).get("observed_model"),
                "sidecarPath": str(dc_path),
            }
        )
    return cases


def _load_holdout_replay_cases(benchmark_dir: Path, limit: int = 10) -> list[dict[str, Any]]:
    hp = Path(benchmark_dir) / "eval" / "holdoutSample.jsonl"
    if not hp.is_file():
        return []
    cases: list[dict[str, Any]] = []
    for line in hp.read_text(encoding="utf-8", errors="replace").splitlines():
        if len(cases) >= limit:
            break
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        raw_msgs = [
            {"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")}
            for m in (rec.get("messagesWithoutCompletion") or [])
            if isinstance(m, dict) and str(m.get("role") or "") != "system"
        ]
        if not raw_msgs:
            continue
        msgs = [{"role": "system", "content": prepareBenchmark.WORK_SYSTEM_PROMPT}, *raw_msgs]
        user_last = next((m["content"] for m in reversed(raw_msgs) if m["role"] == "user"), "")
        cases.append(
            {
                "caseId": str(rec.get("id") or f"holdout-{len(cases)}"),
                "sourceKind": "benchmark_holdout",
                "promptSha256": _sha256_text(json.dumps(msgs, sort_keys=True, ensure_ascii=False)),
                "promptShaVerified": True,
                "messages": msgs,
                "promptPreview": user_last[:220],
                "expectedVerdict": None,
                "referenceOutput": str(rec.get("referenceCompletion") or ""),
                "originAgent": rec.get("product"),
                "originModel": rec.get("modelAfter"),
                "sidecarPath": str(hp),
            }
        )
    return cases


def load_replay_cases(
    *,
    boards_root: Path,
    benchmark_dir: Path,
    source_kind: str = "auto",
    limit: int = 5,
    explicit_cases: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Load recorded decision points for local checkpoint replay."""
    cap = max(1, min(30, int(limit)))
    if explicit_cases:
        norm: list[dict[str, Any]] = []
        for idx, c in enumerate(explicit_cases[:cap]):
            msgs = c.get("messages")
            if not isinstance(msgs, list) or not msgs:
                prompt = str(c.get("prompt") or "")
                msgs = [
                    {"role": "system", "content": prepareBenchmark.WORK_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ]
            norm.append(
                {
                    "caseId": str(c.get("caseId") or f"custom-{idx + 1}"),
                    "sourceKind": str(c.get("sourceKind") or "custom"),
                    "promptSha256": str(
                        c.get("promptSha256")
                        or _sha256_text(json.dumps(msgs, sort_keys=True, ensure_ascii=False))
                    ),
                    "promptShaVerified": True,
                    "messages": msgs,
                    "promptPreview": str(c.get("promptPreview") or msgs[-1].get("content") or "")[:220],
                    "expectedVerdict": c.get("expectedVerdict"),
                    "referenceOutput": str(c.get("referenceOutput") or ""),
                }
            )
        return "custom", norm

    if source_kind in ("decision_capture", "auto"):
        dc_cases = _discover_decision_capture_cases(boards_root, limit=cap)
        if dc_cases or source_kind == "decision_capture":
            return "decision_capture", dc_cases

    holdout = _load_holdout_replay_cases(benchmark_dir, limit=cap)
    return "benchmark_holdout", holdout


def _extract_verdict_token(text: str) -> str | None:
    for line in reversed((text or "").splitlines()):
        stripped = line.strip()
        if stripped.upper().startswith("VERDICT:"):
            rest = stripped.split(":", 1)[1].strip()
            tok = rest.split()[0].upper().strip("-:,.") if rest else ""
            if tok in ("PASS", "REVISE", "FAIL", "DONE", "BLOCKED"):
                return tok
    return None


def build_teamup_local_command(
    *,
    endpoint_url: str,
    model_name: str,
    checkpoint_id: str,
    brief_placeholder: str = "BRIEF.md",
) -> str:
    return (
        f"teamup ask local --local-url {endpoint_url} "
        f"--model {model_name} --checkpoint-id {checkpoint_id} --brief {brief_placeholder}"
    )


def run_checkpoint_replay(
    store: Any,
    *,
    checkpoint_id: str,
    endpoint_url: str,
    model_name: str,
    boards_root: Path,
    benchmark_dir: Path,
    source_kind: str = "auto",
    limit: int = 5,
    dry_run: bool = False,
    timeout: float = 45.0,
    num_ctx: int | None = None,
    explicit_cases: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Replay recorded decision points against a local Studio checkpoint and persist run metrics."""
    valid_url = validate_loopback_endpoint(endpoint_url)
    ckpt = str(checkpoint_id or "").strip() or "local-checkpoint"
    model = str(model_name or "").strip() or ckpt
    resolved_source, cases = load_replay_cases(
        boards_root=boards_root,
        benchmark_dir=benchmark_dir,
        source_kind=source_kind,
        limit=limit,
        explicit_cases=explicit_cases,
    )

    run_id = f"ckpt_replay_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}"
    results: list[dict[str, Any]] = []
    cases_ok = 0
    cases_overflow = 0
    cases_error = 0
    house_passes = 0
    verdict_compared = 0
    verdict_agreed = 0

    for case in cases:
        if dry_run:
            req_preview = build_local_chat_payload(
                endpoint_url=valid_url,
                model_name=model,
                messages=case["messages"],
                num_ctx=num_ctx,
            )
            results.append(
                {
                    "caseId": case["caseId"],
                    "sourceKind": case["sourceKind"],
                    "promptSha256": case["promptSha256"],
                    "promptShaVerified": case.get("promptShaVerified", True),
                    "promptPreview": case["promptPreview"],
                    "status": "dry_run",
                    "overflowDetected": False,
                    "truncateDisabled": req_preview.get("truncate") is False,
                    "shiftDisabled": req_preview.get("shift") is False,
                    "latencySec": 0.0,
                    "scores": None,
                    "verdictObserved": None,
                    "verdictExpected": case.get("expectedVerdict"),
                    "verdictAgreed": None,
                    "output": "",
                    "outputPreview": "",
                    "reasoning": "",
                    "reasoningChars": 0,
                    "rawResponse": None,
                }
            )
            continue

        resp = call_local_checkpoint(
            endpoint_url=valid_url,
            model_name=model,
            messages=case["messages"],
            timeout=timeout,
            num_ctx=num_ctx,
        )
        output_txt = str(resp.get("output") or "")
        reasoning_txt = str(resp.get("reasoning") or "")
        scores = evalBenchmark.score_response(output_txt) if resp["ok"] and output_txt else None
        obs_verdict = _extract_verdict_token(output_txt) if resp["ok"] else None
        exp_verdict = case.get("expectedVerdict")
        agreed: bool | None = None
        if resp["ok"]:
            cases_ok += 1
            if scores and scores.get("houseStyleAllPass"):
                house_passes += 1
            if exp_verdict and obs_verdict:
                verdict_compared += 1
                agreed = obs_verdict == str(exp_verdict).upper()
                if agreed:
                    verdict_agreed += 1
        elif resp.get("overflowDetected"):
            cases_overflow += 1
        else:
            cases_error += 1

        results.append(
            {
                "caseId": case["caseId"],
                "sourceKind": case["sourceKind"],
                "promptSha256": case["promptSha256"],
                "promptShaVerified": case.get("promptShaVerified", True),
                "promptPreview": case["promptPreview"],
                "status": resp["status"],
                "overflowDetected": bool(resp.get("overflowDetected")),
                "truncateDisabled": True,
                "shiftDisabled": True,
                "finishReason": resp.get("finishReason"),
                "latencySec": resp.get("latencySec"),
                "error": resp.get("error"),
                "scores": scores,
                "verdictObserved": obs_verdict,
                "verdictExpected": exp_verdict,
                "verdictAgreed": agreed,
                "output": output_txt,
                "outputPreview": output_txt[:500],
                "reasoning": reasoning_txt,
                "reasoningChars": len(reasoning_txt),
                "rawResponse": resp.get("rawResponse"),
                "usage": resp.get("usage") or {},
            }
        )

    house_rate = round(house_passes / cases_ok, 4) if cases_ok > 0 else None
    agree_rate = round(verdict_agreed / verdict_compared, 4) if verdict_compared > 0 else None
    record = {
        "ok": True,
        "replayRunId": run_id,
        "checkpointId": ckpt,
        "endpointUrl": valid_url,
        "modelName": model,
        "sourceKind": resolved_source,
        "dryRun": bool(dry_run),
        "truncateDisabled": True,
        "shiftDisabled": True,
        "casesTotal": len(cases),
        "casesOk": cases_ok,
        "casesOverflow": cases_overflow,
        "casesError": cases_error,
        "houseStylePassRate": house_rate,
        "agreementRate": agree_rate,
        "promptSha256List": [c["promptSha256"] for c in cases],
        "results": results,
        "teamupCommand": build_teamup_local_command(
            endpoint_url=valid_url,
            model_name=model,
            checkpoint_id=ckpt,
        ),
        "createdAtUtc": _utc_now_iso(),
    }
    if store is not None and hasattr(store, "record_checkpoint_replay"):
        store.record_checkpoint_replay(record)
    return record
