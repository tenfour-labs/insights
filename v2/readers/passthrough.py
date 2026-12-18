"""Local API pass-through logger journals (passthrough.jsonl / .jsonl.zst) -> events.

Reads Tier 1 wire journals captured by `v2/capture/passthroughLogger.py` from
sealed lake snapshots (`lake/raw/<snap>/macLive/passthroughJournals/...`) and
live pass-through folders (`~/data/aiCorpus/live/passthrough/`,
`~/projects/active/*/.teamup/passthrough/`), preferring sealed lake copies on ties.

Emits per-provider products (`claudePassthrough`, `codexPassthrough`,
`geminiPassthrough`, `apiPassthrough`) so each wire journal inherits the right
provider family color in TenFour Insights without colliding with CLI session IDs
or double-counting human prompts in `human_messages`.

Every model reasoning trace, stream-interrupted partial thought, and raw opaque
provider payload (`encrypted_content`, `signature`, `thought_signature`,
`redacted_thinking.data`) is preserved 100% verbatim with SHA-256 digests and
exact line locators (INV-01, INV-06).
"""

from __future__ import annotations

import collections
import glob
import hashlib
import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import zstandard

sys.path.insert(0, os.path.dirname(__file__))
from common import (  # noqa: E402
    HOME,
    LAKE_RAW,
    ROOT,
    EventWriter,
    eid,
    js,
    lake_rel,
    snapshot_globs,
    to_ts,
)

REPORTS = os.path.join(ROOT, "warehouse/reports")
KNOWN_JOURNAL_KINDS = frozenset(
    {
        "request",
        "response_done",
        "sse_delta",
        "thinking_delta",
        "opaque_blob",
        "usage",
        "stream_interrupted",
        "error",
    }
)
OPAQUE_KEYS = ("encrypted_content", "signature", "thought_signature", "ciphertext")


def _sha256_str(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def _safe(s: str | None) -> tuple[str | None, bool]:
    if s is None or s.isascii():
        return s, False
    try:
        s.encode("utf-8")
        return s, False
    except UnicodeEncodeError:
        return s.encode("utf-8", "surrogatepass").decode("utf-8", "replace"), True


def _iter_jsonl_lines(path: str):
    if path.endswith(".zst"):
        with open(path, "rb") as fh:
            reader = io.TextIOWrapper(
                zstandard.ZstdDecompressor().stream_reader(fh, read_size=1 << 20),
                encoding="utf-8",
                errors="replace",
            )
            for line_no, line in enumerate(reader, 1):
                yield line_no, line
    else:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line_no, line in enumerate(fh, 1):
                yield line_no, line


def _is_passthrough_journal(path: str) -> bool:
    """Confirm the file starts with a valid passthroughLogger JSONL record."""
    try:
        for _, line in _iter_jsonl_lines(path):
            s = line.strip()
            if not s:
                continue
            obj = json.loads(s)
            if not isinstance(obj, dict):
                return False
            return (
                obj.get("kind") in KNOWN_JOURNAL_KINDS
                and "provider" in obj
                and "request_id" in obj
            )
    except Exception:
        return False
    return False


def product_for_provider(provider: str | None, model: str | None = None) -> str:
    """Map wire journal provider/model to the warehouse product name."""
    p = (provider or "").lower()
    m = (model or "").lower()
    if "anthropic" in p or "claude" in p or m.startswith("claude"):
        return "claudePassthrough"
    if any(tok in p for tok in ("openai", "chatgpt", "codex")) or m.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return "codexPassthrough"
    if any(tok in p for tok in ("gemini", "google", "vertex")) or "gemini" in m:
        return "geminiPassthrough"
    return "apiPassthrough"


def _extract_opaque_blobs(obj: Any, prefix: str = "") -> list[dict[str, Any]]:
    """Extract raw opaque provider payloads verbatim with SHA-256 digests (INV-06)."""
    found: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        obj_type = str(obj.get("type") or "")
        for key, val in obj.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(val, str) and val:
                is_opaque = (
                    key in OPAQUE_KEYS
                    or key == "redacted_thinking"
                    or (key == "data" and obj_type == "redacted_thinking")
                )
                if is_opaque:
                    raw = val.encode("utf-8", "surrogatepass")
                    found.append(
                        {
                            "field": str(key),
                            "path": path,
                            "value": val,
                            "chars": len(val),
                            "byte_count": len(raw),
                            "sha256": hashlib.sha256(raw).hexdigest(),
                        }
                    )
                    continue
            if isinstance(val, (dict, list)):
                found.extend(_extract_opaque_blobs(val, path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            if isinstance(item, (dict, list)):
                found.extend(_extract_opaque_blobs(item, f"{prefix}[{idx}]"))
    return found


def _parse_raw_sse_frames(body_raw: str) -> list[dict[str, Any]]:
    """Parse SSE frames embedded in a legacy unsplit `response_done.body_raw` payload."""
    frames: list[dict[str, Any]] = []
    norm = body_raw.replace("\r\n", "\n")
    for block in norm.split("\n\n"):
        if not block.strip():
            continue
        sse_event = None
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                sse_event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].lstrip())
        data_raw = "\n".join(data_lines)
        if not data_raw or data_raw.strip() == "[DONE]":
            continue
        try:
            data_json = json.loads(data_raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data_json, dict):
            frames.append({"sse_event": sse_event, "data_json": data_json})
    return frames


def _journal_identity(path: str) -> tuple[str, str | None]:
    """Derive a stable journal key and optional repo cwd from a lake or live path.

    Handles both nested live paths (`.../passthrough/<launch_id>/passthrough.jsonl`)
    and `captureRaw.py` flattened glob filenames (`projects__active__<repo>__.teamup__passthrough__<launch_id>__passthrough.jsonl`).
    """
    p = Path(path)
    stem = p.name
    if stem.endswith(".zst"):
        stem = stem[:-4]
    if stem.endswith(".jsonl"):
        stem = stem[:-6]

    # Reconstruct path parts when captureRaw.py flattened a glob match with `__`
    if "__" in stem:
        parts = tuple(tok for tok in stem.split("__") if tok)
        leaf = parts[-1] if parts else stem
        parent_name = parts[-2] if len(parts) >= 2 else ""
    else:
        parts = p.parts
        leaf = stem
        parent_name = p.parent.name

    repo_cwd = None
    if ".teamup" in parts:
        idx = parts.index(".teamup")
        if idx >= 1:
            repo_name = parts[idx - 1]
            candidate_cwd = os.path.join(HOME, "projects", "active", repo_name)
            if os.path.isdir(candidate_cwd):
                repo_cwd = candidate_cwd

    if leaf in ("passthrough", "journal") and parent_name and parent_name not in ("passthrough", "passthroughJournals"):
        return parent_name, repo_cwd
    if parent_name and parent_name not in ("passthrough", "passthroughJournals", "macLive"):
        return f"{parent_name}/{leaf}", repo_cwd
    return leaf, repo_cwd


def select_winning_copy(cands: list[tuple[int, int, str]]) -> tuple[int, int, str]:
    """Pick the largest journal copy; on ties prefer earlier root_rank (sealed lake over live)."""
    return sorted(cands, key=lambda c: (-c[0], c[1], c[2]))[0]


def discover_journals(raw_root: str | None = None, live_roots: list[str] | None = None) -> list[dict[str, Any]]:
    """Find unique pass-through journals across sealed snapshots and live directories."""
    grouped: dict[str, list[tuple[int, int, str]]] = collections.defaultdict(list)

    # Rank 0: sealed lake snapshots (newest snapshot first within rank 0)
    lake_files = list(reversed(snapshot_globs("macLive/passthroughJournals/**/*.jsonl*", raw_root=raw_root)))
    for fp in lake_files:
        if not os.path.isfile(fp):
            continue
        key, _ = _journal_identity(fp)
        grouped[key].append((os.path.getsize(fp), 0, fp))

    # Rank 1: live directories on disk
    if live_roots is None:
        live_patterns = [
            os.path.join(ROOT, "live/passthrough/*.jsonl*"),
            os.path.join(ROOT, "live/passthrough/*/*.jsonl*"),
            os.path.join(HOME, "projects/active/*/.teamup/passthrough/*/*.jsonl*"),
        ]
        live_files = []
        for pat in live_patterns:
            live_files.extend(sorted(glob.glob(pat)))
    else:
        live_files = []
        for lr in live_roots:
            if os.path.isdir(lr):
                for fp in sorted(glob.glob(os.path.join(lr, "**", "*.jsonl*"), recursive=True)):
                    if os.path.isfile(fp):
                        live_files.append(fp)

    for fp in live_files:
        if not os.path.isfile(fp):
            continue
        key, _ = _journal_identity(fp)
        grouped[key].append((os.path.getsize(fp), 1, fp))

    selected: list[dict[str, Any]] = []
    for key in sorted(grouped):
        size, rank, winner = select_winning_copy(grouped[key])
        if size == 0 or not _is_passthrough_journal(winner):
            continue
        _, repo_cwd = _journal_identity(winner)
        selected.append(
            {
                "key": key,
                "path": winner,
                "size": size,
                "from_lake": rank == 0,
                "copies": len(grouped[key]),
                "cwd": repo_cwd,
            }
        )
    return selected


class _RequestAccumulator:
    """Collects all wire frames for one HTTP request_id and emits reconstructed events."""

    def __init__(self, request_id: str, first_line: int, first_ts: str | None, provider: str) -> None:
        self.request_id = request_id
        self.first_line = first_line
        self.first_ts = first_ts
        self.provider = provider
        self.run_id: str | None = None
        self.launch_id: str | None = None
        self.model: str | None = None

        self.request_line: int | None = None
        self.request_ts: str | None = None
        self.request_rec: dict[str, Any] | None = None

        self.response_done_line: int | None = None
        self.response_done_ts: str | None = None
        self.response_done_rec: dict[str, Any] | None = None

        self.usages: list[tuple[int, str | None, dict[str, Any]]] = []
        self.interrupts: list[tuple[int, str | None, dict[str, Any]]] = []
        self.errors: list[tuple[int, str | None, dict[str, Any]]] = []

        # Anthropic block accumulators keyed by content_block index
        self.anth_blocks: dict[int, dict[str, Any]] = {}
        self.anth_block_order: list[int] = []

        # OpenAI / ChatGPT Responses accumulators keyed by item_id
        self.oai_reasoning: dict[str, dict[str, Any]] = {}
        self.oai_reasoning_order: list[str] = []
        self.oai_messages: dict[str, dict[str, Any]] = {}
        self.oai_message_order: list[str] = []
        self.oai_tools: dict[str, dict[str, Any]] = {}
        self.oai_tool_order: list[str] = []

        # Generic Chat Completions / Gemini streaming fallback
        self.generic_thinking_chunks: list[str] = []
        self.generic_thinking_line: int | None = None
        self.generic_thinking_ts: str | None = None
        self.generic_text_chunks: list[str] = []
        self.generic_text_line: int | None = None
        self.generic_text_ts: str | None = None
        self.extra_opaque_blobs: list[tuple[int, str | None, dict[str, Any]]] = []
        self._seen_opaque_keys: set[tuple[str, str]] = set()

    def _anth_block(self, idx: int, line_no: int, ts: str | None, btype: str | None = None) -> dict[str, Any]:
        blk = self.anth_blocks.get(idx)
        if blk is None:
            blk = {
                "index": idx,
                "type": btype or "unknown",
                "first_line": line_no,
                "last_line": line_no,
                "ts": ts,
                "thinking_parts": [],
                "signature_parts": [],
                "text_parts": [],
                "tool_name": None,
                "tool_id": None,
                "tool_input_parts": [],
                "tool_input_obj": None,
                "redacted_data": None,
                "opaque_blobs": [],
            }
            self.anth_blocks[idx] = blk
            self.anth_block_order.append(idx)
        else:
            blk["last_line"] = line_no
            if btype and blk["type"] == "unknown":
                blk["type"] = btype
        return blk

    def _oai_reason(self, item_id: str, line_no: int, ts: str | None) -> dict[str, Any]:
        slot = self.oai_reasoning.get(item_id)
        if slot is None:
            slot = {
                "id": item_id,
                "first_line": line_no,
                "last_line": line_no,
                "ts": ts,
                "summary_deltas": collections.defaultdict(list),
                "summary_done": {},
                "reasoning_text_deltas": [],
                "reasoning_text_done": [],
                "encrypted_content": None,
                "item_raw": None,
                "opaque_blobs": [],
            }
            self.oai_reasoning[item_id] = slot
            self.oai_reasoning_order.append(item_id)
        else:
            slot["last_line"] = line_no
        return slot

    def _oai_msg(self, item_id: str, line_no: int, ts: str | None) -> dict[str, Any]:
        slot = self.oai_messages.get(item_id)
        if slot is None:
            slot = {
                "id": item_id,
                "first_line": line_no,
                "last_line": line_no,
                "ts": ts,
                "text_deltas": [],
                "text_done": None,
                "phase": None,
            }
            self.oai_messages[item_id] = slot
            self.oai_message_order.append(item_id)
        else:
            slot["last_line"] = line_no
        return slot

    def _oai_tool(self, item_id: str, line_no: int, ts: str | None) -> dict[str, Any]:
        slot = self.oai_tools.get(item_id)
        if slot is None:
            slot = {
                "id": item_id,
                "call_id": None,
                "name": None,
                "item_type": None,
                "first_line": line_no,
                "last_line": line_no,
                "ts": ts,
                "input_deltas": [],
                "input_done": None,
                "item_raw": None,
            }
            self.oai_tools[item_id] = slot
            self.oai_tool_order.append(item_id)
        else:
            slot["last_line"] = line_no
        return slot

    def _consume_sse_data(self, line_no: int, ts: str | None, dj: dict[str, Any]) -> None:
        etype = str(dj.get("type") or "")

        # --- Anthropic SSE ---
        if etype == "message_start" and isinstance(dj.get("message"), dict):
            msg = dj["message"]
            if msg.get("model"):
                self.model = str(msg["model"])
            return

        if etype == "content_block_start" and isinstance(dj.get("content_block"), dict):
            idx = int(dj.get("index", 0))
            cb = dj["content_block"]
            btype = str(cb.get("type") or "unknown")
            blk = self._anth_block(idx, line_no, ts, btype=btype)
            if btype == "thinking":
                if isinstance(cb.get("thinking"), str) and cb["thinking"]:
                    blk["thinking_parts"].append(cb["thinking"])
                if isinstance(cb.get("signature"), str) and cb["signature"]:
                    blk["signature_parts"].append(cb["signature"])
                    self._seen_opaque_keys.add(("signature", _sha256_str(cb["signature"])))
            elif btype == "redacted_thinking":
                if isinstance(cb.get("data"), str) and cb["data"]:
                    blk["redacted_data"] = cb["data"]
                    self._seen_opaque_keys.add(("data", _sha256_str(cb["data"])))
                    blk["opaque_blobs"].extend(_extract_opaque_blobs(cb, prefix=f"content_block[{idx}]"))
            elif btype == "text":
                if isinstance(cb.get("text"), str) and cb["text"]:
                    blk["text_parts"].append(cb["text"])
            elif btype == "tool_use":
                blk["tool_name"] = cb.get("name")
                blk["tool_id"] = cb.get("id")
                if cb.get("input"):
                    blk["tool_input_obj"] = cb["input"]
            return

        if etype == "content_block_delta" and isinstance(dj.get("delta"), dict):
            idx = int(dj.get("index", 0))
            delta = dj["delta"]
            dtype = str(delta.get("type") or "")
            if dtype == "thinking_delta":
                blk = self._anth_block(idx, line_no, ts, btype="thinking")
                if isinstance(delta.get("thinking"), str):
                    blk["thinking_parts"].append(delta["thinking"])
            elif dtype == "signature_delta":
                blk = self._anth_block(idx, line_no, ts, btype="thinking")
                if isinstance(delta.get("signature"), str):
                    blk["signature_parts"].append(delta["signature"])
            elif dtype == "text_delta":
                blk = self._anth_block(idx, line_no, ts, btype="text")
                if isinstance(delta.get("text"), str):
                    blk["text_parts"].append(delta["text"])
            elif dtype == "input_json_delta":
                blk = self._anth_block(idx, line_no, ts, btype="tool_use")
                if isinstance(delta.get("partial_json"), str):
                    blk["tool_input_parts"].append(delta["partial_json"])
            return

        # --- OpenAI / ChatGPT Responses SSE ---
        if etype in ("response.created", "response.in_progress") and isinstance(dj.get("response"), dict):
            resp = dj["response"]
            if resp.get("model"):
                self.model = str(resp["model"])
            return

        if etype == "response.reasoning_summary_text.delta":
            item_id = str(dj.get("item_id") or f"rs_out_{dj.get('output_index', 0)}")
            s_idx = int(dj.get("summary_index", 0))
            slot = self._oai_reason(item_id, line_no, ts)
            if isinstance(dj.get("delta"), str):
                slot["summary_deltas"][s_idx].append(dj["delta"])
            return

        if etype == "response.reasoning_summary_text.done":
            item_id = str(dj.get("item_id") or f"rs_out_{dj.get('output_index', 0)}")
            s_idx = int(dj.get("summary_index", 0))
            slot = self._oai_reason(item_id, line_no, ts)
            if isinstance(dj.get("text"), str):
                slot["summary_done"][s_idx] = dj["text"]
            return

        if etype == "response.reasoning_text.delta":
            item_id = str(dj.get("item_id") or f"rs_out_{dj.get('output_index', 0)}")
            slot = self._oai_reason(item_id, line_no, ts)
            if isinstance(dj.get("delta"), str):
                slot["reasoning_text_deltas"].append(dj["delta"])
            return

        if etype == "response.reasoning_text.done":
            item_id = str(dj.get("item_id") or f"rs_out_{dj.get('output_index', 0)}")
            slot = self._oai_reason(item_id, line_no, ts)
            if isinstance(dj.get("text"), str):
                slot["reasoning_text_done"].append(dj["text"])
            return

        if etype == "response.output_text.delta":
            item_id = str(dj.get("item_id") or f"msg_out_{dj.get('output_index', 0)}")
            slot = self._oai_msg(item_id, line_no, ts)
            if isinstance(dj.get("delta"), str):
                slot["text_deltas"].append(dj["delta"])
            return

        if etype == "response.output_text.done":
            item_id = str(dj.get("item_id") or f"msg_out_{dj.get('output_index', 0)}")
            slot = self._oai_msg(item_id, line_no, ts)
            if isinstance(dj.get("text"), str):
                slot["text_done"] = dj["text"]
            return

        if etype in ("response.custom_tool_call_input.delta", "response.function_call_arguments.delta"):
            item_id = str(dj.get("item_id") or f"tool_out_{dj.get('output_index', 0)}")
            slot = self._oai_tool(item_id, line_no, ts)
            if isinstance(dj.get("delta"), str):
                slot["input_deltas"].append(dj["delta"])
            return

        if etype in ("response.custom_tool_call_input.done", "response.function_call_arguments.done"):
            item_id = str(dj.get("item_id") or f"tool_out_{dj.get('output_index', 0)}")
            slot = self._oai_tool(item_id, line_no, ts)
            val = dj.get("input") if "input" in dj else dj.get("arguments")
            if isinstance(val, str):
                slot["input_done"] = val
            return

        if etype == "response.output_item.added" and isinstance(dj.get("item"), dict):
            item = dj["item"]
            itype = str(item.get("type") or "")
            item_id = str(item.get("id") or f"item_out_{dj.get('output_index', 0)}")
            if itype == "reasoning":
                self._oai_reason(item_id, line_no, ts)
            elif itype == "message":
                slot = self._oai_msg(item_id, line_no, ts)
                if item.get("phase"):
                    slot["phase"] = item["phase"]
            elif itype in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call"):
                slot = self._oai_tool(item_id, line_no, ts)
                slot["item_type"] = itype
                slot["name"] = item.get("name") or itype
                slot["call_id"] = item.get("call_id")
            return

        if etype == "response.output_item.done" and isinstance(dj.get("item"), dict):
            item = dj["item"]
            itype = str(item.get("type") or "")
            item_id = str(item.get("id") or f"item_out_{dj.get('output_index', 0)}")
            if itype == "reasoning":
                slot = self._oai_reason(item_id, line_no, ts)
                slot["item_raw"] = item
                for s_idx, part in enumerate(item.get("summary") or []):
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        slot["summary_done"][s_idx] = part["text"]
                enc = item.get("encrypted_content")
                if isinstance(enc, str) and enc:
                    slot["encrypted_content"] = enc
                    self._seen_opaque_keys.add(("encrypted_content", _sha256_str(enc)))
                slot["opaque_blobs"].extend(_extract_opaque_blobs(item, prefix=f"item[{item_id}]"))
            elif itype == "message":
                slot = self._oai_msg(item_id, line_no, ts)
                if item.get("phase"):
                    slot["phase"] = item["phase"]
                parts = [
                    b.get("text") or ""
                    for b in (item.get("content") or [])
                    if isinstance(b, dict) and isinstance(b.get("text"), str)
                ]
                if parts:
                    slot["text_done"] = "\n".join(parts)
            elif itype in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call"):
                slot = self._oai_tool(item_id, line_no, ts)
                slot["item_type"] = itype
                slot["name"] = item.get("name") or itype
                slot["call_id"] = item.get("call_id")
                slot["item_raw"] = item
                if isinstance(item.get("input"), str):
                    slot["input_done"] = item["input"]
                elif isinstance(item.get("arguments"), str):
                    slot["input_done"] = item["arguments"]
            return

        if etype == "response.completed" and isinstance(dj.get("response"), dict):
            resp = dj["response"]
            if resp.get("model"):
                self.model = str(resp["model"])
            # Backfill any reasoning items or opaque blobs not seen via output_item.done
            for out_idx, item in enumerate(resp.get("output") or []):
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "reasoning":
                    item_id = str(item.get("id") or f"rs_comp_{out_idx}")
                    slot = self._oai_reason(item_id, line_no, ts)
                    if slot["item_raw"] is None:
                        slot["item_raw"] = item
                    enc = item.get("encrypted_content")
                    if isinstance(enc, str) and enc and not slot["encrypted_content"]:
                        slot["encrypted_content"] = enc
                        self._seen_opaque_keys.add(("encrypted_content", _sha256_str(enc)))
                    for s_idx, part in enumerate(item.get("summary") or []):
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            slot["summary_done"].setdefault(s_idx, part["text"])
            return

        # --- OpenAI Chat Completions / Gemini / open-weight streaming ---
        choices = dj.get("choices")
        if isinstance(choices, list):
            if dj.get("model"):
                self.model = str(dj["model"])
            for ch in choices:
                if not isinstance(ch, dict):
                    continue
                delta = ch.get("delta")
                if not isinstance(delta, dict):
                    continue
                rc = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(rc, str) and rc:
                    if self.generic_thinking_line is None:
                        self.generic_thinking_line = line_no
                        self.generic_thinking_ts = ts
                    self.generic_thinking_chunks.append(rc)
                txt = delta.get("content")
                if isinstance(txt, str) and txt:
                    if self.generic_text_line is None:
                        self.generic_text_line = line_no
                        self.generic_text_ts = ts
                    self.generic_text_chunks.append(txt)
            for blob in _extract_opaque_blobs(dj):
                key = (blob["field"], blob["sha256"])
                if key not in self._seen_opaque_keys:
                    self._seen_opaque_keys.add(key)
                    self.extra_opaque_blobs.append((line_no, ts, blob))
            return

        # --- Gemini candidates streaming / opaque thought_signature ---
        candidates = dj.get("candidates")
        if isinstance(candidates, list):
            for cand in candidates:
                if not isinstance(cand, dict):
                    continue
                parts = (cand.get("content") or {}).get("parts") or []
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    txt = part.get("text")
                    if isinstance(txt, str) and txt:
                        if part.get("thought"):
                            if self.generic_thinking_line is None:
                                self.generic_thinking_line = line_no
                                self.generic_thinking_ts = ts
                            self.generic_thinking_chunks.append(txt)
                        else:
                            if self.generic_text_line is None:
                                self.generic_text_line = line_no
                                self.generic_text_ts = ts
                            self.generic_text_chunks.append(txt)
            for blob in _extract_opaque_blobs(dj):
                key = (blob["field"], blob["sha256"])
                if key not in self._seen_opaque_keys:
                    self._seen_opaque_keys.add(key)
                    self.extra_opaque_blobs.append((line_no, ts, blob))

    def add_record(self, line_no: int, rec: dict[str, Any]) -> None:
        ts = rec.get("ts_utc")
        if rec.get("run_id"):
            self.run_id = str(rec["run_id"])
        if rec.get("launch_id"):
            self.launch_id = str(rec["launch_id"])
        kind = rec.get("kind")
        pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}

        if kind == "request":
            self.request_line = line_no
            self.request_ts = ts
            self.request_rec = rec
            bj = pl.get("body_json")
            if isinstance(bj, dict) and bj.get("model"):
                self.model = str(bj["model"])
            return

        if kind in ("sse_delta", "thinking_delta", "opaque_blob"):
            dj = pl.get("data_json")
            if isinstance(dj, dict):
                self._consume_sse_data(line_no, ts, dj)
                # Catch any opaque blobs not already attached to a typed block
                if kind == "opaque_blob":
                    for blob in _extract_opaque_blobs(dj):
                        key = (blob["field"], blob["sha256"])
                        if key not in self._seen_opaque_keys:
                            # Anthropic signature_delta is handled inside anth_blocks
                            if dj.get("type") == "content_block_delta" and (dj.get("delta") or {}).get("type") == "signature_delta":
                                self._seen_opaque_keys.add(key)
                                continue
                            self._seen_opaque_keys.add(key)
                            self.extra_opaque_blobs.append((line_no, ts, blob))
            return

        if kind == "usage":
            self.usages.append((line_no, ts, rec))
            return

        if kind == "stream_interrupted":
            self.interrupts.append((line_no, ts, rec))
            return

        if kind == "error":
            self.errors.append((line_no, ts, rec))
            return

        if kind == "response_done":
            self.response_done_line = line_no
            self.response_done_ts = ts
            self.response_done_rec = rec
            # Handle legacy unsplit SSE stored in response_done.payload.body_raw
            body_raw = pl.get("body_raw")
            if isinstance(body_raw, str) and "data:" in body_raw and int(pl.get("sse_events_count") or 0) == 0:
                for frame in _parse_raw_sse_frames(body_raw):
                    self._consume_sse_data(line_no, ts, frame["data_json"])
            # Handle non-streaming JSON responses stored in response_done.payload.body_json
            bj = pl.get("body_json")
            if isinstance(bj, dict):
                if bj.get("model") and not self.model:
                    self.model = str(bj["model"])
                if isinstance(bj.get("content"), list) and not self.anth_block_order:
                    for b_idx, blk in enumerate(bj["content"]):
                        if isinstance(blk, dict):
                            self._consume_sse_data(
                                line_no,
                                ts,
                                {"type": "content_block_start", "index": b_idx, "content_block": blk},
                            )
                if isinstance(bj.get("output"), list) and not self.oai_reasoning_order and not self.oai_message_order:
                    self._consume_sse_data(line_no, ts, {"type": "response.completed", "response": bj})


def _request_summary(rec: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
    bj = pl.get("body_json") if isinstance(pl.get("body_json"), dict) else {}
    method = pl.get("method") or "POST"
    path = pl.get("path") or ""
    model = bj.get("model")
    reasoning = bj.get("reasoning")
    thinking = bj.get("thinking")
    parts = [f"{method} {path}".strip()]
    if model:
        parts.append(f"model={model}")
    if isinstance(reasoning, dict):
        parts.append(
            f"reasoning={reasoning.get('effort')}/{reasoning.get('summary')}"
        )
    if isinstance(thinking, dict):
        parts.append(f"thinking={thinking.get('type') or thinking}")
    if bj.get("output_config"):
        parts.append(f"output_config={bj.get('output_config')}")

    # Keep full metadata without repeating quadratic full conversation history arrays on every turn
    meta_cj: dict[str, Any] = {
        "request_id": rec.get("request_id"),
        "provider": rec.get("provider"),
        "method": method,
        "path": path,
        "headers": pl.get("headers"),
        "request_bytes": pl.get("request_bytes"),
        "sha256": rec.get("sha256"),
        "byte_offset": rec.get("byte_offset"),
        "model": model,
        "stream": bj.get("stream"),
        "reasoning": reasoning,
        "thinking": thinking,
        "include": bj.get("include"),
        "output_config": bj.get("output_config"),
        "service_tier": bj.get("service_tier"),
        "max_tokens": bj.get("max_tokens") or bj.get("max_output_tokens"),
        "message_count": len(bj["messages"]) if isinstance(bj.get("messages"), list) else None,
        "input_count": len(bj["input"]) if isinstance(bj.get("input"), list) else None,
        "tool_count": len(bj["tools"]) if isinstance(bj.get("tools"), list) else None,
    }
    meta_cj = {k: v for k, v in meta_cj.items() if v is not None}
    return " · ".join(parts), meta_cj


def emit_journal(
    journal: dict[str, Any],
    writers: dict[str, EventWriter],
    stats: collections.Counter,
) -> dict[str, Any]:
    """Parse one pass-through JSONL file and emit normalized events."""
    path = journal["path"]
    lp = lake_rel(path)
    cwd = journal.get("cwd")

    req_map: dict[str, _RequestAccumulator] = {}
    req_order: list[str] = []
    first_provider: str | None = None
    first_launch_id: str | None = None
    first_run_id: str | None = None
    first_model: str | None = None
    raw_lines = 0
    bad_lines = 0

    for line_no, raw in _iter_jsonl_lines(path):
        s = raw.strip()
        if not s:
            continue
        raw_lines += 1
        try:
            rec = json.loads(s)
        except ValueError:
            bad_lines += 1
            continue
        if not isinstance(rec, dict):
            bad_lines += 1
            continue
        rid = str(rec.get("request_id") or f"line_{line_no}")
        prov = str(rec.get("provider") or "unknown")
        if first_provider is None and prov != "unknown":
            first_provider = prov
        if first_launch_id is None and rec.get("launch_id"):
            first_launch_id = str(rec["launch_id"])
        if first_run_id is None and rec.get("run_id"):
            first_run_id = str(rec["run_id"])
        acc = req_map.get(rid)
        if acc is None:
            acc = _RequestAccumulator(rid, line_no, rec.get("ts_utc"), prov)
            req_map[rid] = acc
            req_order.append(rid)
        acc.add_record(line_no, rec)
        if first_model is None and acc.model:
            first_model = acc.model

    if not req_order:
        return {"key": journal["key"], "product": None, "events": 0, "raw_lines": raw_lines}

    product = product_for_provider(first_provider, first_model)
    writer = writers.get(product)
    if writer is None:
        writer = EventWriter(product, preserve_history=False)
        writers[product] = writer

    sid = first_launch_id or journal["key"]
    title = f"{first_provider or product} pass-through · {sid}"
    seq = 0
    emitted = 0
    tmin = tmax = None

    def emit(
        line_no: int,
        tag: str,
        ts_str: str | None,
        role: str,
        kind: str,
        model: str | None,
        text: str | None = None,
        cj: Any = None,
        flags: dict[str, Any] | None = None,
        native_id: str | None = None,
    ) -> None:
        nonlocal seq, emitted, tmin, tmax
        if text == "":
            text = None
        text_clean, bad1 = _safe(text)
        cj_clean, bad2 = _safe(js(cj))
        f = {
            "source": "local_api_passthrough_logger",
            "provider": first_provider,
            "run_id": first_run_id,
            "launch_id": first_launch_id or journal["key"],
            "from_sealed_lake": journal["from_lake"],
        }
        if flags:
            f.update({k: v for k, v in flags.items() if v is not None})
        if bad1 or bad2:
            f["lone_surrogates_replaced"] = True
        locator = f"line:{line_no}#{tag}" if tag else f"line:{line_no}"
        ts_val = to_ts(ts_str)
        if ts_val is not None:
            iso = ts_val.isoformat()
            tmin = iso if tmin is None or iso < tmin else tmin
            tmax = iso if tmax is None or iso > tmax else tmax
        writer.add(
            event_id=eid(product, sid, locator),
            client="passthrough",
            account=None,
            host="mac",
            session_id=sid,
            session_title=title,
            parent_session_id=first_run_id,
            is_subagent=False,
            seq=seq,
            native_id=native_id,
            parent_native_id=None,
            on_main_path=True,
            ts_utc=ts_val,
            role=role,
            kind=kind,
            model=model,
            text=text_clean,
            content_json=cj_clean,
            attachments=None,
            source_flags=js(f),
            cwd=cwd,
            git_branch=None,
            lake_path=lp,
            locator=locator,
        )
        seq += 1
        emitted += 1
        stats[("product_events", product)] += 1
        stats[("rk", role, kind)] += 1

    for rid in req_order:
        acc = req_map[rid]
        model = acc.model or first_model
        interrupted = bool(acc.interrupts)

        # 1. HTTP Request metadata
        if acc.request_rec is not None and acc.request_line is not None:
            summary_txt, req_cj = _request_summary(acc.request_rec)
            emit(
                acc.request_line,
                f"req:{rid}",
                acc.request_ts,
                "meta",
                "meta",
                model,
                text=summary_txt,
                cj=req_cj,
                flags={"record": "request", "request_id": rid, "provider": acc.provider},
                native_id=rid,
            )

        # 2. Anthropic blocks (thinking, redacted_thinking, text, tool_use)
        for b_idx in acc.anth_block_order:
            blk = acc.anth_blocks[b_idx]
            btype = blk["type"]
            if btype == "thinking":
                thinking_txt = "".join(blk["thinking_parts"])
                sig_txt = "".join(blk["signature_parts"])
                cj_obj: dict[str, Any] = {
                    "type": "thinking",
                    "block_index": b_idx,
                    "request_id": rid,
                }
                fl_extra: dict[str, Any] = {
                    "record": "passthrough_thinking",
                    "request_id": rid,
                    "provider": acc.provider,
                    "block_index": b_idx,
                    "last_line": blk["last_line"],
                }
                if interrupted:
                    fl_extra["stream_interrupted"] = True
                if sig_txt:
                    sig_sha = _sha256_str(sig_txt)
                    cj_obj["signature"] = sig_txt
                    cj_obj["signature_chars"] = len(sig_txt)
                    cj_obj["signature_sha256"] = sig_sha
                    fl_extra["opaque_signature"] = True
                    fl_extra["signature_chars"] = len(sig_txt)
                    fl_extra["signature_sha256"] = sig_sha
                    stats["opaque_blobs_preserved"] += 1
                if thinking_txt or sig_txt:
                    emit(
                        blk["first_line"],
                        f"req:{rid}:think:{b_idx}",
                        blk["ts"],
                        "assistant",
                        "thinking",
                        model,
                        text=thinking_txt or None,
                        cj=cj_obj if sig_txt else None,
                        flags=fl_extra,
                        native_id=f"{rid}:blk:{b_idx}",
                    )
            elif btype == "redacted_thinking":
                rdata = blk["redacted_data"] or ""
                r_sha = _sha256_str(rdata) if rdata else None
                stats["opaque_blobs_preserved"] += 1 if rdata else 0
                emit(
                    blk["first_line"],
                    f"req:{rid}:redacted:{b_idx}",
                    blk["ts"],
                    "assistant",
                    "thinking",
                    model,
                    text=None,
                    cj={
                        "type": "redacted_thinking",
                        "block_index": b_idx,
                        "data": rdata,
                        "data_chars": len(rdata),
                        "data_sha256": r_sha,
                        "request_id": rid,
                    },
                    flags={
                        "record": "redacted_thinking",
                        "request_id": rid,
                        "provider": acc.provider,
                        "encrypted": True,
                        "data_chars": len(rdata),
                        "data_sha256": r_sha,
                    },
                    native_id=f"{rid}:blk:{b_idx}",
                )
            elif btype == "text":
                txt = "".join(blk["text_parts"])
                if txt:
                    emit(
                        blk["first_line"],
                        f"req:{rid}:text:{b_idx}",
                        blk["ts"],
                        "assistant",
                        "message",
                        model,
                        text=txt,
                        flags={
                            "record": "passthrough_text",
                            "request_id": rid,
                            "provider": acc.provider,
                            "stream_interrupted": True if interrupted else None,
                        },
                        native_id=f"{rid}:blk:{b_idx}",
                    )
            elif btype == "tool_use":
                tname = blk["tool_name"] or "tool_use"
                raw_in = "".join(blk["tool_input_parts"])
                if not raw_in and blk["tool_input_obj"] is not None:
                    raw_in = json.dumps(blk["tool_input_obj"], ensure_ascii=False)
                emit(
                    blk["first_line"],
                    f"req:{rid}:tool:{b_idx}",
                    blk["ts"],
                    "assistant",
                    "tool_call",
                    model,
                    text=f"{tname}\n{raw_in}" if raw_in else tname,
                    cj={"type": "tool_use", "id": blk["tool_id"], "name": tname, "input_raw": raw_in},
                    flags={"record": "passthrough_tool_use", "request_id": rid, "tool": tname},
                    native_id=blk["tool_id"] or f"{rid}:blk:{b_idx}",
                )

        # 3. OpenAI / ChatGPT Responses reasoning items
        for item_id in acc.oai_reasoning_order:
            slot = acc.oai_reasoning[item_id]
            s_indices = sorted(set(slot["summary_done"]) | set(slot["summary_deltas"]))
            summary_parts: list[str] = []
            for s_idx in s_indices:
                if s_idx in slot["summary_done"]:
                    summary_parts.append(slot["summary_done"][s_idx])
                else:
                    summary_parts.append("".join(slot["summary_deltas"][s_idx]))
            r_parts = list(slot["reasoning_text_done"]) if slot["reasoning_text_done"] else (
                ["".join(slot["reasoning_text_deltas"])] if slot["reasoning_text_deltas"] else []
            )
            all_parts = [p for p in summary_parts + r_parts if p]
            joined = "\n".join(all_parts) if all_parts else None
            enc = slot["encrypted_content"]
            cj_obj = dict(slot["item_raw"]) if isinstance(slot["item_raw"], dict) else {
                "type": "reasoning",
                "id": item_id,
                "summary": [{"type": "summary_text", "text": p} for p in summary_parts],
            }
            fl_extra = {
                "record": "passthrough_reasoning",
                "request_id": rid,
                "provider": acc.provider,
                "last_line": slot["last_line"],
                "stream_interrupted": True if interrupted else None,
            }
            if enc:
                enc_sha = _sha256_str(enc)
                cj_obj["encrypted_content"] = enc
                fl_extra["encrypted"] = True
                fl_extra["encrypted_chars"] = len(enc)
                fl_extra["encrypted_sha256"] = enc_sha
                stats["opaque_blobs_preserved"] += 1
            emit(
                slot["first_line"],
                f"req:{rid}:rs:{item_id}",
                slot["ts"],
                "assistant",
                "thinking",
                model,
                text=joined,
                cj=cj_obj,
                flags=fl_extra,
                native_id=item_id,
            )

        # 4. OpenAI / ChatGPT Responses visible messages
        for item_id in acc.oai_message_order:
            slot = acc.oai_messages[item_id]
            txt = slot["text_done"] if slot["text_done"] is not None else "".join(slot["text_deltas"])
            if txt:
                emit(
                    slot["first_line"],
                    f"req:{rid}:msg:{item_id}",
                    slot["ts"],
                    "assistant",
                    "message",
                    model,
                    text=txt,
                    flags={"record": "passthrough_message", "request_id": rid, "phase": slot["phase"]},
                    native_id=item_id,
                )

        # 5. OpenAI / ChatGPT Responses tool calls
        for item_id in acc.oai_tool_order:
            slot = acc.oai_tools[item_id]
            tname = slot["name"] or slot["item_type"] or "tool_call"
            body = slot["input_done"] if slot["input_done"] is not None else "".join(slot["input_deltas"])
            emit(
                slot["first_line"],
                f"req:{rid}:tool:{item_id}",
                slot["ts"],
                "assistant",
                "tool_call",
                model,
                text=f"{tname}\n{body}" if body else tname,
                cj=slot["item_raw"] or {"id": item_id, "call_id": slot["call_id"], "name": tname, "input": body},
                flags={"record": "passthrough_tool_call", "request_id": rid, "tool": tname},
                native_id=slot["call_id"] or item_id,
            )

        # 6. Generic Chat Completions / Gemini streaming thinking & text
        if acc.generic_thinking_chunks:
            emit(
                acc.generic_thinking_line or acc.first_line,
                f"req:{rid}:gthink",
                acc.generic_thinking_ts or acc.first_ts,
                "assistant",
                "thinking",
                model,
                text="".join(acc.generic_thinking_chunks),
                flags={
                    "record": "passthrough_thinking",
                    "request_id": rid,
                    "provider": acc.provider,
                    "stream_interrupted": True if interrupted else None,
                },
                native_id=f"{rid}:gthink",
            )
        if acc.generic_text_chunks:
            emit(
                acc.generic_text_line or acc.first_line,
                f"req:{rid}:gtext",
                acc.generic_text_ts or acc.first_ts,
                "assistant",
                "message",
                model,
                text="".join(acc.generic_text_chunks),
                flags={"record": "passthrough_text", "request_id": rid, "provider": acc.provider},
                native_id=f"{rid}:gtext",
            )

        # 7. Any remaining standalone opaque blobs (e.g. thought_signature)
        for o_idx, (o_line, o_ts, blob) in enumerate(acc.extra_opaque_blobs):
            stats["opaque_blobs_preserved"] += 1
            emit(
                o_line,
                f"req:{rid}:opaque:{o_idx}",
                o_ts,
                "assistant",
                "thinking",
                model,
                text=None,
                cj=blob,
                flags={
                    "record": "opaque_blob",
                    "request_id": rid,
                    "provider": acc.provider,
                    "encrypted": True,
                    "opaque_field": blob["field"],
                    "opaque_chars": blob["chars"],
                    "opaque_sha256": blob["sha256"],
                },
                native_id=f"{rid}:opaque:{o_idx}",
            )

        # 8. Stream interrupts (preserves mid-stream disconnect / timeout boundary)
        for i_idx, (i_line, i_ts, i_rec) in enumerate(acc.interrupts):
            ipl = i_rec.get("payload") if isinstance(i_rec.get("payload"), dict) else {}
            reason = ipl.get("reason") or ipl.get("error") or "stream_interrupted"
            emit(
                i_line,
                f"req:{rid}:interrupt:{i_idx}",
                i_ts,
                "meta",
                "interrupt",
                model,
                text=f"stream_interrupted: {reason}",
                cj=ipl,
                flags={"record": "stream_interrupted", "request_id": rid, "provider": acc.provider},
                native_id=f"{rid}:interrupt:{i_idx}",
            )

        # 9. Response done + usage summary
        if acc.response_done_rec is not None or acc.usages:
            r_line = acc.response_done_line or acc.usages[-1][0]
            r_ts = acc.response_done_ts or acc.usages[-1][1]
            r_pl = (acc.response_done_rec.get("payload") or {}) if acc.response_done_rec else {}
            usage_list = [u[2].get("payload") for u in acc.usages]
            summary_cj = {
                "request_id": rid,
                "status": r_pl.get("status"),
                "duration_ms": r_pl.get("duration_ms"),
                "response_bytes": r_pl.get("response_bytes"),
                "raw_wire_sha256": r_pl.get("raw_wire_sha256"),
                "sse_events_count": r_pl.get("sse_events_count"),
                "thinking_chars": r_pl.get("thinking_chars"),
                "text_chars": r_pl.get("text_chars"),
                "usage": usage_list[-1] if usage_list else None,
            }
            summary_cj = {k: v for k, v in summary_cj.items() if v is not None}
            emit(
                r_line,
                f"req:{rid}:done",
                r_ts,
                "meta",
                "meta",
                model,
                text=None,
                cj=summary_cj,
                flags={"record": "response_done", "request_id": rid, "provider": acc.provider},
                native_id=f"{rid}:done",
            )

    return {
        "key": journal["key"],
        "session_id": sid,
        "product": product,
        "from_lake": journal["from_lake"],
        "copies": journal["copies"],
        "requests": len(req_order),
        "events": emitted,
        "raw_lines": raw_lines,
        "bad_lines": bad_lines,
        "first_ts": tmin,
        "last_ts": tmax,
    }


def main() -> int:
    t0 = time.time()
    os.makedirs(REPORTS, exist_ok=True)
    journals = discover_journals()
    writers: dict[str, EventWriter] = {}
    stats: collections.Counter = collections.Counter()
    per_journal: list[dict[str, Any]] = []

    for j in journals:
        res = emit_journal(j, writers, stats)
        per_journal.append(res)

    commit_results = {}
    for prod, w in writers.items():
        commit_results[prod] = w.close()

    total_events = sum(r["events"] for r in per_journal)
    report = {
        "journals_found": len(journals),
        "journals_from_sealed_lake": sum(1 for j in journals if j["from_lake"]),
        "journals_from_live_fallback": sum(1 for j in journals if not j["from_lake"]),
        "total_events": total_events,
        "opaque_blobs_preserved": stats["opaque_blobs_preserved"],
        "events_by_product": {
            k[1]: v for k, v in sorted(stats.items(), key=lambda kv: str(kv[0])) if isinstance(k, tuple) and k[0] == "product_events"
        },
        "events_by_role_kind": {
            f"{k[1]}/{k[2]}": v for k, v in sorted(stats.items(), key=lambda kv: str(kv[0])) if isinstance(k, tuple) and k[0] == "rk"
        },
        "commits": commit_results,
        "journals": per_journal,
        "seconds": round(time.time() - t0, 2),
    }
    with open(os.path.join(REPORTS, "passthroughRun.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1, default=str)
    print(
        f"[passthrough] {len(journals)} journals -> {total_events} events "
        f"(opaque_blobs={stats['opaque_blobs_preserved']}) in {report['seconds']}s",
        flush=True,
    )
    print(json.dumps({k: v for k, v in report.items() if k != "journals"}, indent=1, default=str))
    return total_events


if __name__ == "__main__":
    main()
