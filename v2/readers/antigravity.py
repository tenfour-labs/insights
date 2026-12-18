"""Canonical decoder for Antigravity CLI and Antigravity IDE transcripts and swarm boards.

Supports:
- Live roots:
    ~/.gemini/antigravity-cli/brain/  (client="cli")
    ~/.gemini/antigravity/brain/      (client="ide")
- Rescued Phase 0 roots:
    ~/data/aiCorpus/lake/raw/20261211_phase0Rescue/antigravityCli/  (client="cli")
    ~/data/aiCorpus/lake/raw/20261211_phase0Rescue/antigravityIde/  (client="ide")
- Lake snapshots:
    ~/data/aiCorpus/lake/raw/<snapshot>/macLive/antigravityBrain/   (client="cli")

Preserves 100% of plaintext thinking/reasoning traces, tool calls and results, system
messages, checkpoints, errors, unknown record types, swarm boards, and raw opaque
provider fields verbatim inside `content_json` (INV-01, INV-02, INV-06).
Supports both `.jsonl` and Zstandard-compressed `.jsonl.zst` files.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Iterator

import zstandard as zstd

READERS_DIR = Path(__file__).resolve().parent
if str(READERS_DIR) not in sys.path:
    sys.path.insert(0, str(READERS_DIR))

from common import (  # noqa: E402
    EventWriter,
    LAKE_RAW,
    NAMES,
    ROOT,
    eid,
    js,
    lake_rel,
    snapshot_roots,
    to_ts,
)

PRODUCT = "antigravity"
THINKING_KEYS = ("thinking", "thought", "reasoning", "thinking_process")
OPAQUE_KEYS = ("encrypted_content", "signature", "thought_signature", "redacted_thinking", "data")
UUID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)
STRICT_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
SENDER_RE = re.compile(r"sender=([a-zA-Z0-9._:/-]+)")
USER_REQUEST_RE = re.compile(r"<USER_REQUEST>([\s\S]*?)</USER_REQUEST>", re.IGNORECASE)
SYSTEM_MESSAGE_RE = re.compile(r"<SYSTEM_MESSAGE>([\s\S]*?)</SYSTEM_MESSAGE>", re.IGNORECASE)
ADDITIONAL_METADATA_RE = re.compile(
    r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>",
    re.IGNORECASE,
)
SWARM_ASSIGNMENT_RE = re.compile(
    r"(?:You have just started\.\s*)?Your assignment \(recorded on the board as #\d+ for @([a-zA-Z0-9._-]+)\)",
    re.IGNORECASE,
)
SWARM_WORKER_MARKER_RE = re.compile(
    r"<swarm_worker>|swarm_monitor|swarm_narrator|\bswarm_worker\b",
    re.IGNORECASE,
)
SWARM_BOARD_NOTICE_RE = re.compile(
    r"\[swarm\]|\[board\]|new board message #|recorded on the board as #",
    re.IGNORECASE,
)
TEAMMATE_MSG_RE = re.compile(r"<teammate-message\b", re.IGNORECASE)
INTER_AGENT_MSG_RE = re.compile(
    r"\[Message\]\s+timestamp=[^\n]*?sender=([a-zA-Z0-9._:/-]+)",
    re.IGNORECASE,
)
AGENT_BRIEF_RE = re.compile(
    r"^\s*(?:/plan\s+)?(?:dgm\s+)?(?:"
    r"You were started by another agent"
    r"|#\s*One-pass independent audit of a system design"
    r"|The owner of this project wants one open pass from a model built by a different lab"
    r")",
    re.IGNORECASE,
)
SKILL_INJECTION_RE = re.compile(
    r"<SKILL>|The user has mentioned some items in the form @\[ITEM\]|is a \[Slash Command\]:",
    re.IGNORECASE,
)
BARE_SLASH_CMD_RE = re.compile(r"^\s*(/[a-zA-Z0-9._-]+)(?:\s+dgm)?\s*$")
CONVERSATION_ID_JSON_RE = re.compile(
    r'"conversationId"\s*:\s*"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"',
    re.IGNORECASE,
)
AGENT_ROLE_PREFIX_RE = re.compile(r"content=\s*You are (?:the )?([A-Za-z0-9 _.-]{2,48}?)(?:,|\.| \(|\n)", re.IGNORECASE)

DEFAULT_ANTIGRAVITY_ROOTS: tuple[tuple[str, Path], ...] = (
    ("cli", Path.home() / ".gemini" / "antigravity-cli" / "brain"),
    ("ide", Path.home() / ".gemini" / "antigravity" / "brain"),
    ("cli", Path(ROOT) / "lake" / "raw" / "20261211_phase0Rescue" / "antigravityCli"),
    ("ide", Path(ROOT) / "lake" / "raw" / "20261211_phase0Rescue" / "antigravityIde"),
)


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8", "surrogatepass"))


def iter_jsonl_lines(path: Path) -> Iterator[tuple[int, str]]:
    """Yield (1-based line_no, raw_line_without_newline) from `.jsonl` or `.jsonl.zst`."""
    if path.suffix == ".zst" or path.name.endswith(".jsonl.zst"):
        dctx = zstd.ZstdDecompressor()
        with path.open("rb") as raw_fh, dctx.stream_reader(raw_fh) as z_fh:
            text_fh = io.TextIOWrapper(z_fh, encoding="utf-8", errors="replace")
            for idx, line in enumerate(text_fh, 1):
                stripped = line.rstrip("\r\n")
                if stripped:
                    yield idx, stripped
    else:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, 1):
                stripped = line.rstrip("\r\n")
                if stripped:
                    yield idx, stripped


def infer_client_from_path(path: Path, explicit_client: str | None = None) -> str:
    if explicit_client in ("cli", "ide"):
        return explicit_client
    low = str(path).lower()
    if "antigravity-cli" in low or "antigravitycli" in low or "antigravitybrain" in low:
        return "cli"
    if "antigravityide" in low or "/.gemini/antigravity/" in low:
        return "ide"
    return "cli"


def _resolve_transcript_in_brain(brain_dir: Path) -> Path | None:
    """Choose full transcript over compact transcript; supports both `.jsonl` and `.jsonl.zst`."""
    candidates = [
        brain_dir / ".system_generated" / "logs" / "transcript_full.jsonl",
        brain_dir / ".system_generated" / "logs" / "transcript_full.jsonl.zst",
        brain_dir / "logs" / "transcript_full.jsonl",
        brain_dir / "logs" / "transcript_full.jsonl.zst",
        brain_dir / ".system_generated" / "logs" / "transcript.jsonl",
        brain_dir / ".system_generated" / "logs" / "transcript.jsonl.zst",
        brain_dir / "logs" / "transcript.jsonl",
        brain_dir / "logs" / "transcript.jsonl.zst",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _resolve_swarm_dir(brain_dir: Path) -> Path | None:
    for rel in (Path(".system_generated") / "swarm", Path("swarm")):
        cand = brain_dir / rel
        if cand.is_dir() and any(
            (cand / fname).is_file()
            for fname in (
                "members.json",
                "roster.json",
                "board.jsonl",
                "board.jsonl.zst",
                "plan.json",
                "swarm.json",
            )
        ):
            return cand
    return None


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _iter_roster_entries(doc: dict[str, Any] | None) -> list[tuple[str, dict[str, Any]]]:
    if not isinstance(doc, dict):
        return []
    raw_members = doc.get("members")
    if isinstance(raw_members, dict):
        return [
            (str(name), entry)
            for name, entry in sorted(raw_members.items())
            if isinstance(entry, dict)
        ]
    if isinstance(raw_members, list):
        out: list[tuple[str, dict[str, Any]]] = []
        for idx, entry in enumerate(raw_members):
            if isinstance(entry, dict):
                name = str(entry.get("name") or entry.get("member") or f"worker-{idx}")
                out.append((name, entry))
        return out
    return []


def inspect_transcript_attribution(
    transcript_path: Path,
    brain_id: str,
    *,
    is_coordinator: bool = False,
) -> dict[str, Any]:
    """Infer subagent / swarm-worker attribution directly from a transcript's own records.

    Detects:
    - Swarm worker assignments (`Your assignment (recorded on the board as #N for @role)`),
    - `<swarm_worker>`, `swarm_monitor`, `swarm_narrator` markers,
    - `invoke_subagent` child sessions opening with `[Message] timestamp=... sender=<PARENT_UUID>`
      before any `USER_INPUT`,
    - Non-coordinator transcripts calling `swarm_wait` without a human opening `USER_INPUT`.
    """
    is_subagent = False
    is_swarm_worker = False
    parent_session_id: str | None = None
    subagent_role: str | None = None
    saw_user_input = False
    saw_human_opening_user_input = False
    saw_swarm_wait = False

    if not transcript_path.is_file():
        return {
            "is_subagent": False,
            "is_swarm_worker": False,
            "parent_session_id": None,
            "subagent_role": None,
        }

    for line_no, raw_line in iter_jsonl_lines(transcript_path):
        # Scan early lines thoroughly plus any swarm_wait / swarm_worker markers across the file
        if line_no > 20 and "swarm_wait" not in raw_line and "swarm_worker" not in raw_line and "swarm_monitor" not in raw_line and "swarm_narrator" not in raw_line:
            continue
        try:
            rec = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        rtype = str(rec.get("type") or "")
        content = rec.get("content") if isinstance(rec.get("content"), str) else ""

        if rtype == "USER_INPUT":
            saw_user_input = True
            if line_no <= 5:
                req_m = USER_REQUEST_RE.search(content)
                req_body = req_m.group(1).strip() if req_m else content.strip()
                if req_body and not AGENT_BRIEF_RE.match(req_body) and not SWARM_WORKER_MARKER_RE.search(content):
                    saw_human_opening_user_input = True
            if not is_coordinator and SWARM_WORKER_MARKER_RE.search(content):
                is_subagent = True
                is_swarm_worker = True

        elif rtype == "SYSTEM_MESSAGE":
            assign_m = SWARM_ASSIGNMENT_RE.search(content)
            if assign_m and not is_coordinator:
                is_subagent = True
                is_swarm_worker = True
                subagent_role = assign_m.group(1).strip()
            if not is_coordinator and SWARM_WORKER_MARKER_RE.search(content):
                is_subagent = True
                is_swarm_worker = True
                if "swarm_monitor" in content.lower() and not subagent_role:
                    subagent_role = "monitor"
                elif "swarm_narrator" in content.lower() and not subagent_role:
                    subagent_role = "narrator"

            msg_m = INTER_AGENT_MSG_RE.search(content)
            if msg_m:
                raw_sender = msg_m.group(1).strip().split("/", 1)[0]
                if STRICT_UUID_RE.match(raw_sender) and raw_sender.lower() != brain_id.lower():
                    if not saw_user_input and not is_coordinator:
                        is_subagent = True
                        if parent_session_id is None:
                            parent_session_id = raw_sender
                        if subagent_role is None:
                            role_m = AGENT_ROLE_PREFIX_RE.search(content)
                            if role_m:
                                subagent_role = role_m.group(1).strip()

        elif rtype == "PLANNER_RESPONSE":
            for tc in rec.get("tool_calls") or []:
                if isinstance(tc, dict) and str(tc.get("name") or "") == "swarm_wait":
                    saw_swarm_wait = True

    if saw_swarm_wait and not is_coordinator and not saw_human_opening_user_input:
        is_subagent = True
        is_swarm_worker = True

    if is_subagent and not subagent_role:
        subagent_role = "swarm_worker" if is_swarm_worker else "subagent"

    return {
        "is_subagent": is_subagent,
        "is_swarm_worker": is_swarm_worker,
        "parent_session_id": parent_session_id,
        "subagent_role": subagent_role,
    }


def classify_antigravity_turn_origin(
    rtype: str,
    raw_content: str,
    *,
    is_subagent: bool,
    is_swarm_worker: bool,
    subagent_role: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Classify an Antigravity turn into explicit machine-usable `turnOrigin` and flags.

    Allowed `turnOrigin` values:
      "human" | "subagent" | "swarm_worker" | "swarm_board" |
      "system_message" | "agent_brief" | "skill_injection"
    """
    extra: dict[str, Any] = {}
    if subagent_role:
        extra["subagentRole"] = subagent_role

    if is_subagent:
        if rtype == "SYSTEM_MESSAGE" and SWARM_BOARD_NOTICE_RE.search(raw_content):
            return ("swarm_board" if not is_swarm_worker else "swarm_worker"), extra
        return ("swarm_worker" if is_swarm_worker else "subagent"), extra

    if rtype == "SYSTEM_MESSAGE":
        if SWARM_BOARD_NOTICE_RE.search(raw_content) or SWARM_ASSIGNMENT_RE.search(raw_content):
            return "swarm_board", extra
        if SWARM_WORKER_MARKER_RE.search(raw_content):
            return "swarm_worker", extra
        if TEAMMATE_MSG_RE.search(raw_content):
            return "subagent", extra
        msg_m = INTER_AGENT_MSG_RE.search(raw_content)
        if msg_m:
            sender = msg_m.group(1).strip().split("/", 1)[0]
            if sender.lower() != "system":
                extra["sender"] = sender
                return "subagent", extra
        return "system_message", extra

    if rtype == "USER_INPUT":
        req_m = USER_REQUEST_RE.search(raw_content)
        req_body = req_m.group(1).strip() if req_m else ADDITIONAL_METADATA_RE.sub("", raw_content).strip()

        if SWARM_WORKER_MARKER_RE.search(raw_content):
            return "swarm_worker", extra
        if SWARM_BOARD_NOTICE_RE.search(req_body) or SWARM_ASSIGNMENT_RE.search(req_body):
            return "swarm_board", extra
        if TEAMMATE_MSG_RE.search(raw_content):
            return "subagent", extra
        if SYSTEM_MESSAGE_RE.search(req_body):
            return "system_message", extra
        if AGENT_BRIEF_RE.match(req_body):
            return "agent_brief", extra

        # Auto-injected slash-command / skill payloads (for example `/write-swift` + `<SKILL>...`)
        has_skill_payload = bool(SKILL_INJECTION_RE.search(raw_content))
        slash_m = BARE_SLASH_CMD_RE.match(req_body)
        if slash_m and has_skill_payload:
            extra["slashCommand"] = slash_m.group(1)
            return "skill_injection", extra
        if SKILL_INJECTION_RE.search(req_body):
            return "skill_injection", extra
        if not req_body and has_skill_payload:
            return "skill_injection", extra

        return "human", extra

    return "system_message", extra


def load_swarm_index(root_dir: Path) -> dict[str, Any]:
    """Index all coordinator swarms, worker brain IDs, and invoke_subagent children under one root."""
    coordinators: dict[str, dict[str, Any]] = {}
    worker_by_brain_id: dict[str, dict[str, Any]] = {}
    subagent_by_brain_id: dict[str, dict[str, Any]] = {}

    if not root_dir.is_dir():
        return {
            "coordinators": coordinators,
            "worker_by_brain_id": worker_by_brain_id,
            "subagent_by_brain_id": subagent_by_brain_id,
        }

    brain_dirs = sorted(p for p in root_dir.iterdir() if p.is_dir())
    for brain_dir in brain_dirs:
        swarm_dir = _resolve_swarm_dir(brain_dir)
        if swarm_dir is None:
            continue
        coord_id = brain_dir.name
        members_doc = _read_json_file(swarm_dir / "members.json") or {}
        roster_doc = _read_json_file(swarm_dir / "roster.json") or {}
        plan_doc = _read_json_file(swarm_dir / "plan.json") or {}
        swarm_doc = _read_json_file(swarm_dir / "swarm.json") or {}

        title = (
            (members_doc.get("title") if isinstance(members_doc.get("title"), str) else "")
            or (roster_doc.get("title") if isinstance(roster_doc.get("title"), str) else "")
            or (
                plan_doc.get("goal", {}).get("title")
                if isinstance(plan_doc.get("goal"), dict)
                else ""
            )
            or (swarm_doc.get("title") if isinstance(swarm_doc.get("title"), str) else "")
            or ""
        ).strip() or None

        tasks_map = plan_doc.get("tasks") if isinstance(plan_doc.get("tasks"), dict) else {}
        workers: list[dict[str, Any]] = []
        seen_worker_ids: set[str] = set()
        for member_name, raw_m in _iter_roster_entries(members_doc) + _iter_roster_entries(roster_doc):
            conv_id = str(raw_m.get("conversation_id") or raw_m.get("conversationId") or "").strip()
            if not conv_id or conv_id in seen_worker_ids:
                continue
            is_coord = raw_m.get("role") == "coordinator" or member_name == "coordinator" or conv_id == coord_id
            if is_coord:
                continue
            seen_worker_ids.add(conv_id)
            model = (
                raw_m.get("applied_model")
                or raw_m.get("model")
                or raw_m.get("desired_model")
                or None
            )
            w_meta = {
                "member_name": member_name,
                "brain_id": conv_id,
                "coordinator_brain_id": coord_id,
                "swarm_title": title,
                "role": raw_m.get("role") or "worker",
                "phase": raw_m.get("phase"),
                "wake_mode": raw_m.get("wake_mode"),
                "killed": bool(raw_m.get("killed", False)),
                "model": str(model) if model else None,
                "task_brief": tasks_map.get(member_name) if isinstance(tasks_map.get(member_name), str) else None,
                "is_swarm_worker": True,
            }
            workers.append(w_meta)
            worker_by_brain_id[conv_id] = w_meta

        coordinators[coord_id] = {
            "coordinator_brain_id": coord_id,
            "swarm_dir": str(swarm_dir),
            "title": title,
            "workers": workers,
        }

    # Pass 2: link direct invoke_subagent children from parent transcripts AND self-identifying opening messages
    for brain_dir in brain_dirs:
        bid = brain_dir.name
        tpath = _resolve_transcript_in_brain(brain_dir)
        if tpath is None:
            continue
        pending_invoke_roles: list[str] = []
        for _, raw_line in iter_jsonl_lines(tpath):
            if "invoke_subagent" in raw_line:
                try:
                    rec = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("type") == "PLANNER_RESPONSE":
                    for tc in rec.get("tool_calls") or []:
                        if isinstance(tc, dict) and "invoke_subagent" in str(tc.get("name") or "").lower():
                            args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                            role_lbl = str(
                                args.get("Role")
                                or args.get("role")
                                or args.get("name")
                                or args.get("TypeName")
                                or "subagent"
                            ).strip()
                            pending_invoke_roles.append(role_lbl)
            elif "conversationId" in raw_line:
                for m in CONVERSATION_ID_JSON_RE.finditer(raw_line):
                    child_id = m.group(1)
                    if child_id.lower() != bid.lower() and child_id not in worker_by_brain_id:
                        role_lbl = pending_invoke_roles.pop(0) if pending_invoke_roles else "subagent"
                        subagent_by_brain_id[child_id] = {
                            "brain_id": child_id,
                            "parent_session_id": bid,
                            "subagent_role": role_lbl,
                            "is_swarm_worker": False,
                        }

        if bid not in coordinators and bid not in worker_by_brain_id and bid not in subagent_by_brain_id:
            inferred = inspect_transcript_attribution(tpath, bid, is_coordinator=False)
            if inferred["is_subagent"]:
                subagent_by_brain_id[bid] = {
                    "brain_id": bid,
                    "parent_session_id": inferred["parent_session_id"],
                    "subagent_role": inferred["subagent_role"] or ("swarm_worker" if inferred["is_swarm_worker"] else "subagent"),
                    "is_swarm_worker": inferred["is_swarm_worker"],
                }

    return {
        "coordinators": coordinators,
        "worker_by_brain_id": worker_by_brain_id,
        "subagent_by_brain_id": subagent_by_brain_id,
    }


def _extract_opaque_summary(record: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Record exact byte lengths and SHA-256 hashes of opaque fields without altering raw data."""
    found: dict[str, dict[str, Any]] = {}
    for key in OPAQUE_KEYS:
        val = record.get(key)
        if isinstance(val, str) and val:
            found[key] = {
                "chars": len(val),
                "bytes": len(val.encode("utf-8", "surrogatepass")),
                "sha256": _sha256_text(val),
            }
    return found


def _extract_thinking_text(record: dict[str, Any]) -> str | None:
    for key in THINKING_KEYS:
        val = record.get(key)
        if isinstance(val, str) and val != "":
            return val
    return None


def _extract_user_title_snippet(raw: str) -> str | None:
    m = USER_REQUEST_RE.search(raw)
    body = m.group(1).strip() if m else raw.strip()
    if not body:
        return None
    single = re.sub(r"\s+", " ", body).strip()
    return single[:120] if single else None


def _safe_lake_path(path: Path, lake_path: str | None = None) -> str:
    if lake_path is not None:
        return lake_path
    try:
        rel = lake_rel(str(path))
        if not rel.startswith(".."):
            return rel
    except Exception:
        pass
    return str(path)


def _make_warehouse_row(
    *,
    product: str,
    client: str,
    host: str,
    session_id: str,
    session_title: str | None,
    parent_session_id: str | None,
    is_subagent: bool,
    seq: int,
    native_id: str | None,
    parent_native_id: str | None,
    ts_utc: Any,
    role: str,
    kind: str,
    model: str | None,
    text: str | None,
    content_json: Any,
    attachments: Any,
    source_flags: dict[str, Any] | None,
    cwd: str | None,
    git_branch: str | None,
    lake_path: str,
    locator: str,
    event_key_parts: tuple[Any, ...],
) -> dict[str, Any]:
    row = {
        "event_id": eid(*event_key_parts),
        "product": product,
        "client": client,
        "account": None,
        "host": host,
        "session_id": session_id,
        "session_title": session_title,
        "parent_session_id": parent_session_id,
        "is_subagent": bool(is_subagent),
        "seq": int(seq),
        "native_id": native_id,
        "parent_native_id": parent_native_id,
        "on_main_path": True,
        "ts_utc": ts_utc,
        "role": role,
        "kind": kind,
        "model": model,
        "text": text,
        "content_json": js(content_json) if not isinstance(content_json, str) else content_json,
        "attachments": js(attachments) if not isinstance(attachments, str) else attachments,
        "source_flags": js(source_flags) if not isinstance(source_flags, str) else source_flags,
        "cwd": cwd,
        "git_branch": git_branch,
        "lake_path": lake_path,
        "locator": locator,
    }
    return row


def decode_antigravity_transcript(
    transcript_path: str | Path,
    *,
    brain_id: str | None = None,
    client: str | None = None,
    host: str = "mac",
    parent_session_id: str | None = None,
    is_subagent: bool | None = None,
    is_swarm_worker: bool | None = None,
    session_title: str | None = None,
    member_name: str | None = None,
    subagent_role: str | None = None,
    lake_path: str | None = None,
) -> list[dict[str, Any]]:
    """Decode one Antigravity CLI or IDE transcript (`.jsonl` or `.jsonl.zst`) into warehouse event rows.

    Preserves 100% of thinking text, tool calls/results, system messages, checkpoints,
    errors, unknown record types, and raw opaque fields verbatim in `content_json`, while
    explicitly setting `is_subagent`, `parent_session_id`, `source_flags["turnOrigin"]`,
    and `source_flags["subagentRole"]` so subagent and swarm-worker prompts are never
    misattributed as human typing.
    """
    tpath = Path(transcript_path)
    resolved_client = infer_client_from_path(tpath, client)
    resolved_brain_id = brain_id
    brain_dir: Path | None = None
    if not resolved_brain_id:
        parts = tpath.parts
        for idx, part in enumerate(parts):
            if part == ".system_generated" and idx > 0:
                resolved_brain_id = parts[idx - 1]
                brain_dir = Path(*parts[:idx])
                break
        if not resolved_brain_id:
            resolved_brain_id = tpath.parent.parent.name if tpath.parent.name == "logs" else tpath.stem
            brain_dir = tpath.parent.parent if tpath.parent.name == "logs" else tpath.parent
    else:
        for idx, part in enumerate(tpath.parts):
            if part == ".system_generated" and idx > 0:
                brain_dir = Path(*tpath.parts[:idx])
                break

    has_own_swarm_dir = bool(brain_dir and _resolve_swarm_dir(brain_dir))
    inferred_attr = inspect_transcript_attribution(
        tpath,
        resolved_brain_id,
        is_coordinator=has_own_swarm_dir,
    )
    resolved_is_swarm_worker = (
        bool(is_swarm_worker)
        if is_swarm_worker is not None
        else (bool(member_name) or bool(inferred_attr["is_swarm_worker"]))
    )
    resolved_is_subagent = (
        bool(is_subagent)
        if is_subagent is not None
        else (resolved_is_swarm_worker or bool(inferred_attr["is_subagent"]))
    )
    if resolved_is_swarm_worker:
        resolved_is_subagent = True
    resolved_parent_id = parent_session_id or inferred_attr["parent_session_id"]
    resolved_role = subagent_role or member_name or inferred_attr["subagent_role"]
    if resolved_is_subagent and not resolved_role:
        resolved_role = "swarm_worker" if resolved_is_swarm_worker else "subagent"

    lpath = _safe_lake_path(tpath, lake_path)
    rows: list[dict[str, Any]] = []
    pending_tools: list[dict[str, Any]] = []
    inferred_title: str | None = session_title
    active_model: str | None = None
    active_cwd: str | None = None
    seq = 0

    for line_no, raw_line in iter_jsonl_lines(tpath):
        locator = f"L{line_no}"
        try:
            rec = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            seq += 1
            rows.append(
                _make_warehouse_row(
                    product=PRODUCT,
                    client=resolved_client,
                    host=host,
                    session_id=resolved_brain_id,
                    session_title=inferred_title,
                    parent_session_id=resolved_parent_id,
                    is_subagent=resolved_is_subagent,
                    seq=seq,
                    native_id=f"parse_err:{line_no}",
                    parent_native_id=None,
                    ts_utc=None,
                    role="meta",
                    kind="meta",
                    model=active_model,
                    text=raw_line,
                    content_json={"parse_error": str(exc), "raw_line": raw_line},
                    attachments=None,
                    source_flags={"type": "PARSE_ERROR", "line_no": line_no},
                    cwd=active_cwd,
                    git_branch=None,
                    lake_path=lpath,
                    locator=locator,
                    event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, "line", line_no, "parse_error"),
                )
            )
            continue

        if not isinstance(rec, dict):
            seq += 1
            rows.append(
                _make_warehouse_row(
                    product=PRODUCT,
                    client=resolved_client,
                    host=host,
                    session_id=resolved_brain_id,
                    session_title=inferred_title,
                    parent_session_id=resolved_parent_id,
                    is_subagent=resolved_is_subagent,
                    seq=seq,
                    native_id=f"non_dict:{line_no}",
                    parent_native_id=None,
                    ts_utc=None,
                    role="meta",
                    kind="meta",
                    model=active_model,
                    text=raw_line,
                    content_json={"raw_value": rec},
                    attachments=None,
                    source_flags={"type": "NON_DICT", "line_no": line_no},
                    cwd=active_cwd,
                    git_branch=None,
                    lake_path=lpath,
                    locator=locator,
                    event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, "line", line_no, "non_dict"),
                )
            )
            continue

        rtype = str(rec.get("type") or "")
        step_index = rec.get("step_index")
        step_id = str(step_index) if step_index is not None else f"L{line_no}"
        ts_utc = to_ts(rec.get("created_at") or rec.get("timestamp"))
        rec_cwd = rec.get("cwd") or rec.get("working_directory")
        if isinstance(rec_cwd, str) and rec_cwd.strip():
            active_cwd = rec_cwd.strip()
        if isinstance(rec.get("model"), str) and rec["model"].strip():
            active_model = rec["model"].strip()

        base_flags: dict[str, Any] = {"type": rtype, "step_index": step_index}
        if rec.get("source"):
            base_flags["source"] = rec["source"]
        if rec.get("status"):
            base_flags["status"] = rec["status"]
        if member_name:
            base_flags["member_name"] = member_name
        if resolved_role:
            base_flags["subagentRole"] = resolved_role
        if resolved_is_swarm_worker:
            base_flags["isSwarmWorker"] = True
        for tok_k in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens"):
            if rec.get(tok_k) is not None:
                base_flags[tok_k] = rec[tok_k]

        if rtype == "USER_INPUT":
            raw_content = rec.get("content") if isinstance(rec.get("content"), str) else ""
            if inferred_title is None and raw_content:
                inferred_title = _extract_user_title_snippet(raw_content)
            turn_origin, origin_extra = classify_antigravity_turn_origin(
                rtype,
                raw_content,
                is_subagent=resolved_is_subagent,
                is_swarm_worker=resolved_is_swarm_worker,
                subagent_role=resolved_role,
            )
            is_human_req = turn_origin == "human" and bool(USER_REQUEST_RE.search(raw_content))
            u_flags = dict(
                base_flags,
                **origin_extra,
                turnOrigin=turn_origin,
                has_user_request_tag=is_human_req,
            )
            seq += 1
            rows.append(
                _make_warehouse_row(
                    product=PRODUCT,
                    client=resolved_client,
                    host=host,
                    session_id=resolved_brain_id,
                    session_title=inferred_title,
                    parent_session_id=resolved_parent_id,
                    is_subagent=resolved_is_subagent,
                    seq=seq,
                    native_id=f"{step_id}:user",
                    parent_native_id=None,
                    ts_utc=ts_utc,
                    role="user",
                    kind="message",
                    model=None,
                    text=raw_content,
                    content_json=rec,
                    attachments=None,
                    source_flags=u_flags,
                    cwd=active_cwd,
                    git_branch=None,
                    lake_path=lpath,
                    locator=locator,
                    event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, step_id, line_no, "user"),
                )
            )
            continue

        if rtype == "SYSTEM_MESSAGE":
            raw_content = rec.get("content") if isinstance(rec.get("content"), str) else ""
            turn_origin, origin_extra = classify_antigravity_turn_origin(
                rtype,
                raw_content,
                is_subagent=resolved_is_subagent,
                is_swarm_worker=resolved_is_swarm_worker,
                subagent_role=resolved_role,
            )
            s_flags = dict(base_flags, **origin_extra, turnOrigin=turn_origin)
            sm = SENDER_RE.search(raw_content)
            if sm:
                s_flags["sender"] = sm.group(1)
            seq += 1
            rows.append(
                _make_warehouse_row(
                    product=PRODUCT,
                    client=resolved_client,
                    host=host,
                    session_id=resolved_brain_id,
                    session_title=inferred_title,
                    parent_session_id=resolved_parent_id,
                    is_subagent=resolved_is_subagent,
                    seq=seq,
                    native_id=f"{step_id}:system",
                    parent_native_id=None,
                    ts_utc=ts_utc,
                    role="system",
                    kind="context_injection",
                    model=None,
                    text=raw_content,
                    content_json=rec,
                    attachments=None,
                    source_flags=s_flags,
                    cwd=active_cwd,
                    git_branch=None,
                    lake_path=lpath,
                    locator=locator,
                    event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, step_id, line_no, "system"),
                )
            )
            continue

        if rtype == "CHECKPOINT":
            raw_content = rec.get("content") if isinstance(rec.get("content"), str) else ""
            seq += 1
            rows.append(
                _make_warehouse_row(
                    product=PRODUCT,
                    client=resolved_client,
                    host=host,
                    session_id=resolved_brain_id,
                    session_title=inferred_title,
                    parent_session_id=resolved_parent_id,
                    is_subagent=resolved_is_subagent,
                    seq=seq,
                    native_id=f"{step_id}:checkpoint",
                    parent_native_id=None,
                    ts_utc=ts_utc,
                    role="system",
                    kind="compaction_summary",
                    model=active_model,
                    text=raw_content,
                    content_json=rec,
                    attachments=None,
                    source_flags=dict(base_flags, turnOrigin="system_message"),
                    cwd=active_cwd,
                    git_branch=None,
                    lake_path=lpath,
                    locator=locator,
                    event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, step_id, line_no, "checkpoint"),
                )
            )
            continue

        if rtype == "ERROR_MESSAGE":
            err_text = rec.get("error") if isinstance(rec.get("error"), str) else rec.get("content")
            seq += 1
            rows.append(
                _make_warehouse_row(
                    product=PRODUCT,
                    client=resolved_client,
                    host=host,
                    session_id=resolved_brain_id,
                    session_title=inferred_title,
                    parent_session_id=resolved_parent_id,
                    is_subagent=resolved_is_subagent,
                    seq=seq,
                    native_id=f"{step_id}:error",
                    parent_native_id=None,
                    ts_utc=ts_utc,
                    role="system",
                    kind="meta",
                    model=active_model,
                    text=err_text if isinstance(err_text, str) else None,
                    content_json=rec,
                    attachments=None,
                    source_flags=dict(base_flags, is_error=True, turnOrigin="system_message"),
                    cwd=active_cwd,
                    git_branch=None,
                    lake_path=lpath,
                    locator=locator,
                    event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, step_id, line_no, "error"),
                )
            )
            continue

        if rtype == "PLANNER_RESPONSE":
            emitted_any = False
            thinking_text = _extract_thinking_text(rec)
            opaque_meta = _extract_opaque_summary(rec)

            if thinking_text is not None or opaque_meta:
                t_flags = dict(base_flags)
                if opaque_meta:
                    t_flags["opaque_fields"] = opaque_meta
                seq += 1
                rows.append(
                    _make_warehouse_row(
                        product=PRODUCT,
                        client=resolved_client,
                        host=host,
                        session_id=resolved_brain_id,
                        session_title=inferred_title,
                        parent_session_id=resolved_parent_id,
                        is_subagent=resolved_is_subagent,
                        seq=seq,
                        native_id=f"{step_id}:thinking",
                        parent_native_id=None,
                        ts_utc=ts_utc,
                        role="assistant",
                        kind="thinking",
                        model=active_model,
                        text=thinking_text if thinking_text is not None else "",
                        content_json=rec,
                        attachments=None,
                        source_flags=t_flags,
                        cwd=active_cwd,
                        git_branch=None,
                        lake_path=lpath,
                        locator=f"{locator}#thinking",
                        event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, step_id, line_no, "thinking"),
                    )
                )
                emitted_any = True

            content_text = rec.get("content")
            if isinstance(content_text, str) and content_text != "":
                seq += 1
                rows.append(
                    _make_warehouse_row(
                        product=PRODUCT,
                        client=resolved_client,
                        host=host,
                        session_id=resolved_brain_id,
                        session_title=inferred_title,
                        parent_session_id=resolved_parent_id,
                        is_subagent=resolved_is_subagent,
                        seq=seq,
                        native_id=f"{step_id}:message",
                        parent_native_id=None,
                        ts_utc=ts_utc,
                        role="assistant",
                        kind="message",
                        model=active_model,
                        text=content_text,
                        content_json=rec,
                        attachments=None,
                        source_flags=base_flags,
                        cwd=active_cwd,
                        git_branch=None,
                        lake_path=lpath,
                        locator=f"{locator}#message",
                        event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, step_id, line_no, "message"),
                    )
                )
                emitted_any = True

            tool_calls = rec.get("tool_calls") if isinstance(rec.get("tool_calls"), list) else []
            for ti, raw_call in enumerate(tool_calls):
                if not isinstance(raw_call, dict):
                    continue
                tname = str(raw_call.get("name") or "tool")
                targs = raw_call.get("args") if "args" in raw_call else raw_call.get("arguments")
                call_id = str(raw_call.get("id") or f"{step_id}:t{ti}")
                args_str = (
                    targs
                    if isinstance(targs, str)
                    else json.dumps(targs, ensure_ascii=False, sort_keys=True)
                )
                call_flags = dict(base_flags, tool=tname, tool_use_id=call_id, tool_index=ti)
                seq += 1
                rows.append(
                    _make_warehouse_row(
                        product=PRODUCT,
                        client=resolved_client,
                        host=host,
                        session_id=resolved_brain_id,
                        session_title=inferred_title,
                        parent_session_id=resolved_parent_id,
                        is_subagent=resolved_is_subagent,
                        seq=seq,
                        native_id=call_id,
                        parent_native_id=f"{step_id}:thinking" if thinking_text is not None else None,
                        ts_utc=ts_utc,
                        role="assistant",
                        kind="tool_call",
                        model=active_model,
                        text=f"{tname}\n{args_str}",
                        content_json=raw_call,
                        attachments=None,
                        source_flags=call_flags,
                        cwd=active_cwd,
                        git_branch=None,
                        lake_path=lpath,
                        locator=f"{locator}#tool_call:{ti}",
                        event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, step_id, line_no, "tool_call", ti, call_id),
                    )
                )
                pending_tools.append({"call_id": call_id, "tool": tname})
                emitted_any = True

            if not emitted_any:
                seq += 1
                rows.append(
                    _make_warehouse_row(
                        product=PRODUCT,
                        client=resolved_client,
                        host=host,
                        session_id=resolved_brain_id,
                        session_title=inferred_title,
                        parent_session_id=resolved_parent_id,
                        is_subagent=resolved_is_subagent,
                        seq=seq,
                        native_id=f"{step_id}:planner_empty",
                        parent_native_id=None,
                        ts_utc=ts_utc,
                        role="assistant",
                        kind="meta",
                        model=active_model,
                        text=None,
                        content_json=rec,
                        attachments=None,
                        source_flags=base_flags,
                        cwd=active_cwd,
                        git_branch=None,
                        lake_path=lpath,
                        locator=locator,
                        event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, step_id, line_no, "planner_empty"),
                    )
                )
            continue

        if rtype == "GENERIC":
            raw_content = rec.get("content") if isinstance(rec.get("content"), str) else ""
            raw_err = rec.get("error") if isinstance(rec.get("error"), str) else ""
            combined = f"{raw_err}\n{raw_content}".strip() if (raw_err and raw_content) else (raw_err or raw_content)
            is_err = rec.get("status") == "ERROR" or bool(raw_err)
            g_flags = dict(base_flags)
            if is_err:
                g_flags["is_error"] = True

            if pending_tools:
                matched = pending_tools.pop(0)
                g_flags["tool"] = matched["tool"]
                g_flags["tool_use_id"] = matched["call_id"]
                role_val = "tool"
                kind_val = "tool_result"
                parent_nid = matched["call_id"]
            else:
                role_val = "meta"
                kind_val = "meta"
                parent_nid = None

            seq += 1
            rows.append(
                _make_warehouse_row(
                    product=PRODUCT,
                    client=resolved_client,
                    host=host,
                    session_id=resolved_brain_id,
                    session_title=inferred_title,
                    parent_session_id=resolved_parent_id,
                    is_subagent=resolved_is_subagent,
                    seq=seq,
                    native_id=f"{step_id}:generic",
                    parent_native_id=parent_nid,
                    ts_utc=ts_utc,
                    role=role_val,
                    kind=kind_val,
                    model=None,
                    text=combined,
                    content_json=rec,
                    attachments=None,
                    source_flags=g_flags,
                    cwd=active_cwd,
                    git_branch=None,
                    lake_path=lpath,
                    locator=locator,
                    event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, step_id, line_no, kind_val),
                )
            )
            continue

        # Preserve any unknown Antigravity record type verbatim
        seq += 1
        rows.append(
            _make_warehouse_row(
                product=PRODUCT,
                client=resolved_client,
                host=host,
                session_id=resolved_brain_id,
                session_title=inferred_title,
                parent_session_id=resolved_parent_id,
                is_subagent=resolved_is_subagent,
                seq=seq,
                native_id=f"{step_id}:unknown",
                parent_native_id=None,
                ts_utc=ts_utc,
                role="meta",
                kind="meta",
                model=active_model,
                text=rec.get("content") if isinstance(rec.get("content"), str) else None,
                content_json=rec,
                attachments=None,
                source_flags=dict(base_flags, unknown_type=True),
                cwd=active_cwd,
                git_branch=None,
                lake_path=lpath,
                locator=locator,
                event_key_parts=(PRODUCT, resolved_client, resolved_brain_id, step_id, line_no, "unknown"),
            )
        )

    # Backfill inferred session_title onto earlier rows if discovered after SYSTEM_MESSAGE
    if inferred_title:
        for row in rows:
            if not row["session_title"]:
                row["session_title"] = inferred_title

    return rows


def decode_antigravity_swarm(
    swarm_dir: str | Path,
    coordinator_brain_id: str,
    *,
    client: str = "cli",
    host: str = "mac",
    lake_path_prefix: str | None = None,
) -> dict[str, Any]:
    """Decode one `.system_generated/swarm/` folder (members.json, plan.json, board.jsonl[.zst])."""
    sdir = Path(swarm_dir)
    members_doc = _read_json_file(sdir / "members.json") or {}
    roster_doc = _read_json_file(sdir / "roster.json") or {}
    plan_doc = _read_json_file(sdir / "plan.json") or {}
    swarm_doc = _read_json_file(sdir / "swarm.json") or {}

    title = (
        (members_doc.get("title") if isinstance(members_doc.get("title"), str) else "")
        or (roster_doc.get("title") if isinstance(roster_doc.get("title"), str) else "")
        or (plan_doc.get("goal", {}).get("title") if isinstance(plan_doc.get("goal"), dict) else "")
        or (swarm_doc.get("title") if isinstance(swarm_doc.get("title"), str) else "")
        or ""
    ).strip() or None

    board_path = sdir / "board.jsonl"
    if not board_path.is_file():
        zst_board = sdir / "board.jsonl.zst"
        board_path = zst_board if zst_board.is_file() else board_path

    messages: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    if board_path.is_file():
        lpath = lake_path_prefix or _safe_lake_path(board_path)
        for line_no, raw_line in iter_jsonl_lines(board_path):
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            bseq = rec.get("seq", line_no)
            agent_name = str(rec.get("agent") or "")
            text = str(rec.get("text") or "")
            ts_utc = to_ts(rec.get("time") or rec.get("ts") or rec.get("timestamp"))
            msg_entry = {
                "seq": bseq,
                "agent": agent_name,
                "kind": rec.get("kind") or "message",
                "text": text,
                "time": rec.get("time"),
                "ts_utc": ts_utc.isoformat() if ts_utc else None,
                "request_id": rec.get("request_id"),
                "locator": f"L{line_no}",
            }
            messages.append(msg_entry)
            events.append(
                _make_warehouse_row(
                    product=PRODUCT,
                    client=client,
                    host=host,
                    session_id=coordinator_brain_id,
                    session_title=title,
                    parent_session_id=None,
                    is_subagent=False,
                    seq=int(bseq) if isinstance(bseq, int) else line_no,
                    native_id=f"swarm_board:{bseq}",
                    parent_native_id=None,
                    ts_utc=ts_utc,
                    role="meta",
                    kind="meta",
                    model=None,
                    text=text,
                    content_json=rec,
                    attachments=None,
                    source_flags={
                        "stream": "swarm_board",
                        "turnOrigin": "swarm_board",
                        "subagentRole": agent_name or None,
                        "agent": agent_name,
                        "board_seq": bseq,
                        "board_kind": rec.get("kind") or "message",
                    },
                    cwd=None,
                    git_branch=None,
                    lake_path=lpath,
                    locator=f"L{line_no}",
                    event_key_parts=(PRODUCT, client, coordinator_brain_id, "swarm_board", bseq, line_no),
                )
            )

    raw_members = members_doc.get("members") if isinstance(members_doc.get("members"), dict) else {}
    return {
        "coordinator_brain_id": coordinator_brain_id,
        "client": client,
        "title": title,
        "swarm_dir": str(sdir),
        "members": raw_members,
        "member_count": len(raw_members),
        "messages": messages,
        "message_count": len(messages),
        "events": events,
    }


def discover_antigravity_sessions(
    roots: list[Path | tuple[str, Path]] | None = None,
) -> list[dict[str, Any]]:
    """Discover all Antigravity CLI and IDE sessions across provided or default roots."""
    scan_list: list[tuple[str | None, Path]] = []
    if roots is None:
        scan_list = [(c, p) for c, p in DEFAULT_ANTIGRAVITY_ROOTS if p.is_dir()]
    else:
        for item in roots:
            if isinstance(item, tuple):
                scan_list.append((item[0], Path(item[1])))
            else:
                p = Path(item)
                scan_list.append((None, p))

    discovered: list[dict[str, Any]] = []
    for explicit_client, root_dir in scan_list:
        if not root_dir.is_dir():
            continue
        client = infer_client_from_path(root_dir, explicit_client)
        swarm_index = load_swarm_index(root_dir)
        worker_by_id = swarm_index["worker_by_brain_id"]
        subagent_by_id = swarm_index.get("subagent_by_brain_id") or {}

        for brain_dir in sorted(p for p in root_dir.iterdir() if p.is_dir()):
            tpath = _resolve_transcript_in_brain(brain_dir)
            sdir = _resolve_swarm_dir(brain_dir)
            if tpath is None and sdir is None:
                continue
            bid = brain_dir.name
            wmeta = worker_by_id.get(bid)
            smeta = subagent_by_id.get(bid)
            cmeta = swarm_index["coordinators"].get(bid)
            title = None
            if wmeta:
                title = f"{wmeta['member_name']} ({wmeta['swarm_title']})" if wmeta.get("swarm_title") else wmeta["member_name"]
            elif smeta and smeta.get("subagent_role"):
                title = smeta["subagent_role"]
            elif cmeta and cmeta.get("title"):
                title = cmeta["title"]

            is_sub = bool(wmeta or smeta)
            is_sw = bool(wmeta) or bool(smeta and smeta.get("is_swarm_worker"))
            parent_id = (
                wmeta["coordinator_brain_id"]
                if wmeta
                else (smeta.get("parent_session_id") if smeta else None)
            )
            role_name = (
                wmeta["member_name"]
                if wmeta
                else (smeta.get("subagent_role") if smeta else None)
            )

            discovered.append(
                {
                    "brain_id": bid,
                    "client": client,
                    "root_dir": str(root_dir),
                    "transcript_path": str(tpath) if tpath else None,
                    "swarm_dir": str(sdir) if sdir else None,
                    "is_subagent": is_sub,
                    "is_swarm_worker": is_sw,
                    "parent_session_id": parent_id,
                    "member_name": wmeta["member_name"] if wmeta else None,
                    "subagent_role": role_name,
                    "session_title": title,
                }
            )
    return discovered


def decode_antigravity_root(
    root_dir: str | Path,
    *,
    client: str | None = None,
    host: str = "mac",
    include_swarm_board_events: bool = True,
) -> dict[str, Any]:
    """Decode every Antigravity transcript and swarm board under one root directory."""
    rpath = Path(root_dir)
    resolved_client = infer_client_from_path(rpath, client)
    sessions = discover_antigravity_sessions([(resolved_client, rpath)])

    all_events: list[dict[str, Any]] = []
    swarms: list[dict[str, Any]] = []
    thinking_count = 0
    thinking_chars = 0
    tool_call_count = 0
    tool_result_count = 0

    for sess in sessions:
        if sess["transcript_path"]:
            s_events = decode_antigravity_transcript(
                sess["transcript_path"],
                brain_id=sess["brain_id"],
                client=resolved_client,
                host=host,
                parent_session_id=sess["parent_session_id"],
                is_subagent=sess["is_subagent"],
                is_swarm_worker=sess.get("is_swarm_worker"),
                session_title=sess["session_title"],
                member_name=sess.get("member_name"),
                subagent_role=sess.get("subagent_role"),
            )
            all_events.extend(s_events)
            for ev in s_events:
                if ev["kind"] == "thinking":
                    thinking_count += 1
                    thinking_chars += len(ev["text"] or "")
                elif ev["kind"] == "tool_call":
                    tool_call_count += 1
                elif ev["kind"] == "tool_result":
                    tool_result_count += 1

        if sess["swarm_dir"]:
            sw = decode_antigravity_swarm(
                sess["swarm_dir"],
                sess["brain_id"],
                client=resolved_client,
                host=host,
            )
            swarms.append(sw)
            if include_swarm_board_events:
                all_events.extend(sw["events"])

    return {
        "root_dir": str(rpath),
        "product": PRODUCT,
        "client": resolved_client,
        "schema_columns": list(NAMES),
        "sessions": sessions,
        "swarms": swarms,
        "events": all_events,
        "stats": {
            "session_count": len(sessions),
            "subagent_count": sum(1 for s in sessions if s.get("is_subagent")),
            "swarm_worker_count": sum(1 for s in sessions if s.get("is_swarm_worker")),
            "transcript_count": sum(1 for s in sessions if s["transcript_path"]),
            "swarm_count": len(swarms),
            "swarm_message_count": sum(s["message_count"] for s in swarms),
            "event_count": len(all_events),
            "thinking_count": thinking_count,
            "thinking_chars": thinking_chars,
            "tool_call_count": tool_call_count,
            "tool_result_count": tool_result_count,
        },
    }


def _discover_flat_glob_transcripts(
    glob_dir: Path,
    *,
    client: str,
) -> list[dict[str, Any]]:
    """Discover flattened dailyCapture glob transcripts (.gemini__antigravity-cli__brain__<uuid>__...)."""
    if not glob_dir.is_dir():
        return []
    by_bid: dict[str, list[Path]] = {}
    for fpath in sorted(glob_dir.iterdir()):
        if not fpath.is_file():
            continue
        if not (fpath.name.endswith(".jsonl") or fpath.name.endswith(".jsonl.zst")):
            continue
        if "transcript" not in fpath.name:
            continue
        m = UUID_RE.search(fpath.name)
        if not m:
            continue
        bid = m.group(1).lower()
        by_bid.setdefault(bid, []).append(fpath)

    out: list[dict[str, Any]] = []
    for bid, files in sorted(by_bid.items()):
        # Prefer transcript_full over compact transcript, then largest size
        files.sort(
            key=lambda p: (
                0 if "transcript_full" in p.name else 1,
                -p.stat().st_size,
                p.name,
            )
        )
        chosen = files[0]
        out.append(
            {
                "brain_id": bid,
                "client": client,
                "transcript_path": chosen,
                "swarm_dir": None,
                "parent_session_id": None,
                "is_subagent": False,
                "is_swarm_worker": False,
                "session_title": None,
                "member_name": None,
                "subagent_role": None,
            }
        )
    return out


def select_winning_antigravity_candidate(cands: list[dict[str, Any]]) -> dict[str, Any]:
    """Choose full transcript over compact, largest byte size, sealed lake snapshot on ties, then brain metadata."""
    ordered = sorted(
        cands,
        key=lambda c: (
            1 if c.get("is_full") else 0,
            int(c.get("t_size") or 0),
            1 if c.get("is_sealed") else 0,
            1 if c.get("has_swarm") else 0,
            1 if c.get("has_parent") else 0,
        ),
        reverse=True,
    )
    return ordered[0]


def collect_all_antigravity_sources() -> list[tuple[str, str, Path]]:
    """Return all sealed lake-snapshot (newest first) and live Antigravity roots (kind, client, path)."""
    sources: list[tuple[str, str, Path]] = []
    seen: set[Path] = set()

    def _add(kind: str, client: str, p: Path) -> None:
        if not p.is_dir():
            return
        rp = p.resolve()
        if rp in seen:
            return
        seen.add(rp)
        sources.append((kind, client, p))

    # 1. Every sealed snapshot in lake/raw/ (newest first so sealed snapshots win size ties)
    for _, snap_path_str in reversed(snapshot_roots()):
        sp = Path(snap_path_str)
        _add("brain", "cli", sp / "antigravityCli")
        _add("brain", "ide", sp / "antigravityIde")
        _add("brain", "cli", sp / "macLive" / "antigravityBrain")
        _add("brain", "ide", sp / "macLive" / "antigravityIdeBrain")
        _add("brain", "cli", sp / "fgBackstage" / "antigravityBrain")
        _add("brain", "ide", sp / "fgBackstage" / "antigravityIdeBrain")
        _add("flat_glob", "cli", sp / "macLive" / "antigravityCliTranscripts")
        _add("flat_glob", "ide", sp / "macLive" / "antigravityIdeTranscripts")

    # 2. Live Mac CLI & IDE roots (wins whenever strictly larger/newer than sealed snapshots)
    _add("brain", "cli", Path.home() / ".gemini" / "antigravity-cli" / "brain")
    _add("brain", "ide", Path.home() / ".gemini" / "antigravity" / "brain")

    return sources


def main() -> int:
    """Decode all Antigravity CLI and IDE sessions across live + lake snapshots into Parquet."""
    sources = collect_all_antigravity_sources()
    lake_raw_resolved = Path(LAKE_RAW).resolve()
    candidates_by_sid: dict[str, list[dict[str, Any]]] = {}

    for kind, client, root_path in sources:
        is_sealed = False
        try:
            root_path.resolve().relative_to(lake_raw_resolved)
            is_sealed = True
        except ValueError:
            is_sealed = False
        if kind == "brain":
            discovered = discover_antigravity_sessions([(client, root_path)])
        else:
            discovered = _discover_flat_glob_transcripts(root_path, client=client)
        for sess in discovered:
            bid = str(sess["brain_id"]).lower()
            tp = sess.get("transcript_path")
            sd = sess.get("swarm_dir")
            if tp is None and sd is None:
                continue
            t_size = Path(tp).stat().st_size if tp and Path(tp).is_file() else 0
            is_full = bool(tp and "transcript_full" in Path(tp).name)
            candidates_by_sid.setdefault(bid, []).append(
                {
                    **sess,
                    "brain_id": bid,
                    "client": sess.get("client") or client,
                    "source_root": str(root_path),
                    "is_sealed": is_sealed,
                    "is_full": is_full,
                    "t_size": t_size,
                    "has_swarm": sd is not None,
                    "has_parent": bool(sess.get("parent_session_id")),
                }
            )

    writer = EventWriter(PRODUCT)
    copies_report: dict[str, Any] = {}
    role_kind_counts: dict[str, int] = {}
    sessions_emitted = 0
    swarms_emitted = 0
    seen_eids: set[str] = set()

    for bid, cands in sorted(candidates_by_sid.items()):
        cands.sort(
            key=lambda c: (
                1 if c["is_full"] else 0,
                c["t_size"],
                1 if c["is_sealed"] else 0,
                1 if c["has_swarm"] else 0,
                1 if c["has_parent"] else 0,
            ),
            reverse=True,
        )
        win = select_winning_antigravity_candidate(cands)
        # Borrow swarm_dir / parent metadata from another candidate for the same brain_id if winner came from flat_glob
        swarm_dir = win.get("swarm_dir") or next((c["swarm_dir"] for c in cands if c.get("swarm_dir")), None)
        parent_id = win.get("parent_session_id") or next((c["parent_session_id"] for c in cands if c.get("parent_session_id")), None)
        is_sub = bool(win.get("is_subagent") or any(c.get("is_subagent") for c in cands))
        is_sw = bool(win.get("is_swarm_worker") or any(c.get("is_swarm_worker") for c in cands))
        title = win.get("session_title") or next((c["session_title"] for c in cands if c.get("session_title")), None)
        member_name = win.get("member_name") or next((c["member_name"] for c in cands if c.get("member_name")), None)
        sub_role = win.get("subagent_role") or next((c["subagent_role"] for c in cands if c.get("subagent_role")), None)

        events: list[dict[str, Any]] = []
        if win.get("transcript_path"):
            events.extend(
                decode_antigravity_transcript(
                    win["transcript_path"],
                    brain_id=bid,
                    client=win["client"],
                    host="mac",
                    parent_session_id=parent_id,
                    is_subagent=is_sub,
                    is_swarm_worker=is_sw,
                    session_title=title,
                    member_name=member_name,
                    subagent_role=sub_role,
                )
            )
        if swarm_dir:
            sw = decode_antigravity_swarm(swarm_dir, bid, client=win["client"], host="mac")
            if sw["events"]:
                swarms_emitted += 1
                events.extend(sw["events"])

        emitted_here = 0
        for ev in events:
            ev_id = str(ev.get("event_id") or "")
            if not ev_id or ev_id in seen_eids:
                continue
            seen_eids.add(ev_id)
            rk = f"{ev.get('role')}:{ev.get('kind')}"
            role_kind_counts[rk] = role_kind_counts.get(rk, 0) + 1
            writer.add(**ev)
            emitted_here += 1

        if emitted_here > 0:
            sessions_emitted += 1
            copies_report[bid] = {
                "chosen": str(win.get("transcript_path") or swarm_dir),
                "client": win["client"],
                "events": emitted_here,
                "candidates": [
                    {
                        "path": str(c.get("transcript_path") or c.get("swarm_dir")),
                        "bytes": c["t_size"],
                        "isFull": c["is_full"],
                    }
                    for c in cands
                ],
            }

    total_events = writer.close()
    reports_dir = Path(ROOT) / "warehouse" / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "antigravityCopies.json").write_text(
        json.dumps(copies_report, indent=1) + "\n", encoding="utf-8"
    )
    summary = {
        "product": PRODUCT,
        "rootsScanned": len(sources),
        "sessions": sessions_emitted,
        "swarms": swarms_emitted,
        "events": total_events,
        "eventsByRoleKind": role_kind_counts,
    }
    (reports_dir / "antigravityReaderStats.json").write_text(
        json.dumps(summary, indent=1) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, indent=1))
    return total_events


__all__ = [
    "PRODUCT",
    "DEFAULT_ANTIGRAVITY_ROOTS",
    "iter_jsonl_lines",
    "infer_client_from_path",
    "inspect_transcript_attribution",
    "classify_antigravity_turn_origin",
    "load_swarm_index",
    "discover_antigravity_sessions",
    "decode_antigravity_transcript",
    "decode_antigravity_swarm",
    "decode_antigravity_root",
    "collect_all_antigravity_sources",
    "select_winning_antigravity_candidate",
    "main",
]

if __name__ == "__main__":
    main()
