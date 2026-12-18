"""Claude Code session logs and Cowork sessions -> events (products `claudeCode` and `cowork`).

Raw shapes
- Claude Code: one JSONL file per session under `.claude/projects/<folder>/<sessionId>.jsonl`.
  Subagent logs sit beside it in `<sessionId>/subagents/agent-*.jsonl` (also under
  `subagents/workflows/wf_*/`). Each line is one record. `user` and `assistant` records hold an
  API message; every other type (attachment, system, queue-operation, mode, custom-title, ...)
  is session state. The reader finds transcripts by sniffing every `*.jsonl` in the lake, so a
  session in an unlisted folder is still read.
- Cowork (Claude desktop app): a folder `local_<id>` with `audit.jsonl` (the stream the app records:
  SDK messages, permission requests and answers, hook and task notices) and an inner
  `.claude/projects/.../<cliSessionId>.jsonl` written by the Claude Code process the app runs.
  `local_<id>.json` beside the folder holds title, model, account, and the system prompt.
  Both logs describe the same conversation and share message uuids. One Cowork session becomes
  one session (`session_id = local_<id>`): metadata, then the inner transcript, then the audit
  stream (`source_flags.stream` says which). An audit event that repeats a transcript event
  (same uuid, same text) gets `replayed: true`, so a message is counted once.

Decisions a reader of the table should know
- Copies (rule 9): the copy with the most lines wins; the choice list goes to
  `warehouse/reports/claudeCodeCopies.json`.
- Replays (rule 10): events with the same uuid and the same text are grouped. The copy kept
  unflagged is, in order: the one whose record `sessionId` equals the file it sits in, then the
  earliest-starting session, then a main session before a subagent. Every other copy gets
  `replayed: true`. This also covers a record written twice inside one file (compaction and
  resume rewrite kept messages under the same uuid). Records with no uuid (queue operations,
  titles, modes) count as replays when the same line, byte for byte, sits in another session's file.
- `kind` for a user text record comes only from source flags: `isCompactSummary` ->
  compaction_summary, `isMeta` (audit: `isSynthetic`) -> context_injection, text that is exactly
  the harness sentinel "[Request interrupted by user...]" -> interrupt, anything else -> message.
  Queued prompts, slash commands, and dialog answers keep their raw text and flags.
- Base64 payloads (images, PDFs) are not copied into `content_json`; `attachments` lists each one
  with its size and the SHA-256 of the base64 text. The bytes stay in the lake at `locator`.
- `on_main_path` is left empty: these logs store a parent pointer per record (kept in
  `parent_native_id`) but no marker for the branch the user ended on.
- Desktop metadata (`local_*.json` of the Code tab) fills `session_title` and `client="desktop"`
  for sessions whose id equals `cliSessionId`. Large or credential-bearing metadata keys are
  left out of the session's first event and listed there under `omittedKeys`.
"""
import collections, hashlib, json, os, re
from concurrent.futures import ProcessPoolExecutor

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from common import (
    EVENTS_DIR, RAW, ROOT, EventWriter, commit_product_batches, eid, js,
    lake_rel, rel_in_snapshot, snapshot_of, snapshot_roots, to_ts,
)

REPORTS = os.path.join(ROOT, "warehouse/reports")
WORKERS = max(2, min(12, (os.cpu_count() or 4) - 2))

HOSTS = [  # first matching path prefix (within a snapshot) wins
    ("macLive/", "mac"),
    ("fgBackstage/", "fgBackstage"),
    ("gathered/claudeHistoryReview/macPreReset20260819/", "mac"),
    ("gathered/claudeHistoryReview/hermesStagingMac20260812Only/", "mac"),
    ("gathered/claudeHistoryReview/macDesktopApps/", "mac"),
    ("gathered/claudeHistoryReview/fgBackstage/windowsClaudeApp/", "windows"),
    ("gathered/claudeHistoryReview/fgBackstage/", "fgBackstage"),
    ("gathered/claudeHistoryReview/windowsDrive/", "windows"),
    ("augustStaging/corpusStaging/3080/", "fgBackstage"),   # Same Linux host.
    ("augustStaging/corpusStaging/x10/wsl-home-20260415/", "wsl"),
    ("archives/agentCleanup20261011SessionHistory/claude-projects-archive/", "mac"),
]
ROOT_ORDER = ["macLive/"]                                   # tie between equal copies: live copy first
SKIP_NAMES = {"history.jsonl", "claudeHistory.jsonl", "audit.jsonl", "journal.jsonl", "skill-injections.jsonl"}
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
LOCAL_DIR_RE = re.compile(r"/(local_[0-9a-f-]{36})/")
LOCAL_META_RE = re.compile(r"^(local_[0-9a-f-]{36})\.json$")
COWORK_ROOT_RE = re.compile(r"/(claudeDesktopLocalAgentSessions|localAgentModeSessions|local-agent-mode-sessions)/")
DESKTOP_CODE_RE = re.compile(r"/(claudeDesktopCodeSessions|claudeCodeSessions|claude-code-sessions)/")
INTERRUPT_RE = re.compile(r"^\[Request interrupted by user[^\]\n]*\]$")

# Record types this reader gives a meaning to. Anything else is counted as unknown (rule 1).
KNOWN_TYPES = {
    "user", "assistant", "system", "attachment", "summary", "queue-operation", "last-prompt", "custom-title",
    "ai-title", "agent-name", "agent-setting", "agent-color", "mode", "permission-mode", "file-history-snapshot",
    "file-history-delta", "progress", "bridge-session", "worktree-state", "frame-link", "session-owner", "pr-link",
    "tools-used", "cost-state", "artifact-autoreact-ledger", "artifact-comment-monitor",
}
SNIFF_TYPES = KNOWN_TYPES | {"atis-latch", "api-request", "api-request-blob", "api-request-shape"}
AUDIT_TYPES = {"user", "assistant", "system", "result", "tool_progress", "rate_limit_event", "command_lifecycle",
               "tool_use_summary"}
TEXT_FIELD = {"summary": "summary", "last-prompt": "lastPrompt", "custom-title": "customTitle", "ai-title": "aiTitle",
              "agent-name": "agentName", "queue-operation": "content", "system": "content"}
# Flags copied by name from a record into source_flags when present.
REC_FLAGS = (
    "subtype", "isMeta", "isSidechain", "isCompactSummary", "isVisibleInTranscriptOnly", "userType", "permissionMode",
    "entrypoint", "origin", "sourceToolAssistantUUID", "sourceToolUseID", "agentId", "teamName", "agentName",
    "promptSource", "turnOrigin", "promptId", "sessionKind", "clientPlatform", "permissionDecision", "toolDenialKind",
    "userFeedback", "queuePriority", "queueSkipAttachments", "queueSkipSlashCommands", "queueTranscriptOnly",
    "interruptedMessageId", "interruptedByShutdown", "stackedExpansion", "stackedOriginalInput", "toolEndsTurn",
    "isApiErrorMessage", "level", "imagePasteIds", "operation", "reason", "explicit", "mode",
    "thinkingDisplay", "thinkingDurationMs", "effort", "perTurnEffort", "requestedModel",
    "requestId", "requestRef", "apiBlockIndex",
)
ATT_FLAGS = ("commandMode", "origin", "isMeta", "humanTurn", "hookName", "hookEvent", "exitCode", "source_uuid",
             "decision")
AUDIT_FLAGS = ("subtype", "parent_tool_use_id", "isReplay", "isSynthetic", "origin", "client_platform",
               "subagent_type", "tool_name", "tool_use_id", "decision", "granted", "status", "state", "outcome",
               "hook_event", "hook_name", "is_error", "source", "decision_reason_type")
AUDIT_TEXT = ("result", "output", "summary", "prompt", "message", "description")
ENVELOPE = {"uuid", "parentUuid", "timestamp", "cwd", "gitBranch", "sessionId", "type", "toolUseResult"}
META_DROP = {"remoteMcpServersConfig", "enabledMcpTools", "systemPrompt"}   # tokens, bulk, or written as a separate event


# ---------------------------------------------------------------------------------------------
# small helpers

def host_of(rel, cwd=None):
    inner = rel_in_snapshot(rel)
    for prefix, host in HOSTS:
        if inner.startswith(prefix):
            return host
    if cwd:                                     # folders with no fixed host: the record's cwd says it
        if re.match(r"^[A-Za-z]:[\\/]", cwd):
            return "windows"
        if cwd.startswith("/mnt/"):
            return "wsl"
        if cwd.startswith("/Users/"):
            return "mac"
    return None


def sha(s):
    return hashlib.sha256(s.encode("utf-8", "surrogatepass")).hexdigest()


def strip_b64(o, atts):
    """Copy of `o` with base64 payloads replaced by a stub. Each payload is listed in `atts`."""
    if isinstance(o, dict):
        if o.get("type") in ("image", "document") and isinstance(o.get("source"), dict):
            src = o["source"]
            a = {"type": o["type"], "sourceType": src.get("type"), "mediaType": src.get("media_type")}
            if isinstance(src.get("data"), str):
                a.update(b64Chars=len(src["data"]), b64Sha256=sha(src["data"]))
                src = dict(src, data=None, dataOmitted={"b64Chars": a["b64Chars"], "b64Sha256": a["b64Sha256"]})
            elif src.get("url") or src.get("file_id"):
                a["ref"] = src.get("url") or src.get("file_id")
            atts.append(a)
            return {k: (src if k == "source" else strip_b64(v, atts)) for k, v in o.items()}
        if o.get("type") == "base64" and isinstance(o.get("data"), str):
            a = {"type": "base64", "mediaType": o.get("media_type"), "b64Chars": len(o["data"]),
                 "b64Sha256": sha(o["data"])}
            atts.append(a)
            return dict(o, data=None, dataOmitted={"b64Chars": a["b64Chars"], "b64Sha256": a["b64Sha256"]})
        out = {}
        for k, v in o.items():
            if k == "base64" and isinstance(v, str) and len(v) > 1024:
                a = {"type": "base64", "mediaType": o.get("type"), "b64Chars": len(v), "b64Sha256": sha(v)}
                atts.append(a)
                out[k] = None
                out["base64Omitted"] = {"b64Chars": a["b64Chars"], "b64Sha256": a["b64Sha256"]}
            else:
                out[k] = strip_b64(v, atts)
        return out
    if isinstance(o, list):
        return [strip_b64(v, atts) for v in o]
    return o


def joined_text(content):
    """Readable text of a block list: plain strings and text blocks, joined with one newline."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b if isinstance(b, str) else b.get("text") for b in content
                 if isinstance(b, str) or (isinstance(b, dict) and b.get("type") == "text")]
        parts = [p for p in parts if isinstance(p, str)]
        return "\n".join(parts) if parts else None
    return None


def attachment_text(a):
    for key in ("content", "text", "prompt", "snippet", "banner", "turnReminder", "stdout", "stderr"):
        v = a.get(key)
        if isinstance(v, str) and v:
            return v
        if isinstance(v, list) and v:
            t = joined_text(v)
            if t is not None:
                return t
        if isinstance(v, dict):                 # file and memory attachments nest the file text
            f = v.get("file") if isinstance(v.get("file"), dict) else v
            if isinstance(f.get("content"), str):
                return f["content"]
    return None


def tool_call_text(block):
    return f"{block.get('name')}\n{json.dumps(block.get('input'), ensure_ascii=False)}"


def user_kind(text, summary=False, injected=False):
    if summary:
        return "compaction_summary"
    if injected:
        return "context_injection"
    return "interrupt" if text is not None and INTERRUPT_RE.match(text) else "message"


def message_rows(msg, default_role, flags, base, tools, stats, tool_use_result, summary=False, injected=False):
    """Events for one API message (rule 4): text blocks of a user message join into one event;
    each tool result, thinking block, and tool call is a separate event. Returns rows in block order."""
    role = msg.get("role") or default_role
    content = msg.get("content")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    plain = isinstance(content, str)
    if not isinstance(blocks, list) or not blocks:
        atts = []
        return [dict(base, role=role, kind="meta", content_json=strip_b64(msg, atts), attachments=atts, flags=flags)]
    rows, texts, kept, first = [], [], [], None
    for i, b in enumerate(blocks):
        bt = b.get("type") if isinstance(b, dict) else None
        atts = []
        if bt == "tool_result":
            cj = strip_b64(b, atts)
            if tool_use_result is not None:     # the structured result belongs to the record's first result block
                cj = dict(cj, toolUseResult=strip_b64(tool_use_result, atts))
                tool_use_result = None
            f = dict(flags, tool_use_id=b.get("tool_use_id"))
            if b.get("is_error"):
                f["is_error"] = True
            if tools.get(b.get("tool_use_id")):
                f["tool"] = tools[b.get("tool_use_id")]
            rows.append((i, dict(base, role=role, kind="tool_result", text=joined_text(b.get("content")),
                                 content_json=cj, attachments=atts, flags=f)))
        elif role != "user" and bt in ("thinking", "redacted_thinking"):
            rows.append((i, dict(base, role=role, kind="thinking", text=b.get("thinking"), content_json=b,
                                 flags=flags)))
        elif role != "user" and bt in ("tool_use", "server_tool_use", "mcp_tool_use"):
            tools[b.get("id")] = b.get("name")
            rows.append((i, dict(base, role=role, kind="tool_call", text=tool_call_text(b),
                                 content_json=strip_b64(b, atts), attachments=atts,
                                 flags=dict(flags, tool=b.get("name"), tool_use_id=b.get("id")))))
        elif role != "user" and bt == "text":
            extra = set(b) - {"type", "text"}
            rows.append((i, dict(base, role=role, kind="message", text=b.get("text"),
                                 content_json=b if extra else None, flags=flags)))
        elif role != "user":
            stats["unknownBlocks"][f"{role}:{bt}"] += 1
            rows.append((i, dict(base, role=role, kind="meta", content_json=strip_b64(b, atts), attachments=atts,
                                 flags=flags)))
        else:                                   # user text, image, document: parts of one message event
            first = i if first is None else first
            kept.append(b)
            if isinstance(b, str):
                texts.append(b)
            elif bt == "text" and isinstance(b.get("text"), str):
                texts.append(b["text"])
    if first is not None:
        atts = []
        cj = None if plain else strip_b64(kept, atts)
        text = "\n".join(texts) if texts else None
        rows.append((first, dict(base, role=role, kind=user_kind(text, summary, injected), text=text,
                                 content_json=cj, attachments=atts, flags=flags)))
    rows.sort(key=lambda x: x[0])
    return [dict(r, blk=None if plain else i) for i, r in rows]


# ---------------------------------------------------------------------------------------------
# one Claude Code record -> rows

def record_rows(rec, own_sid, tools, stats):
    t = rec.get("type")
    stats["types"][t] += 1
    known = t in KNOWN_TYPES
    if not known:
        stats["unknownTypes"][str(t)] += 1
    flags = {"type": t}
    for k in REC_FLAGS:
        if rec.get(k) is not None:
            flags[k] = rec[k]
    if rec.get("toolUseResult") is not None:
        flags["toolUseResult"] = True
    if rec.get("sessionId") and rec["sessionId"] != own_sid:
        flags["sessionId"] = rec["sessionId"]   # the record names another session: copied history
    ts = rec.get("timestamp")
    if ts is None and isinstance(rec.get("snapshot"), dict):
        ts = rec["snapshot"].get("timestamp")
    base = dict(native_id=rec.get("uuid"), parent_native_id=rec.get("parentUuid"), ts_utc=to_ts(ts),
                cwd=rec.get("cwd") or None, git_branch=rec.get("gitBranch") or None)
    msg = rec.get("message")
    if t == "user" and isinstance(msg, dict):
        return message_rows(msg, "user", flags, base, tools, stats, rec.get("toolUseResult"),
                            summary=bool(rec.get("isCompactSummary")), injected=bool(rec.get("isMeta")))
    if t == "assistant" and isinstance(msg, dict):
        for k_out, k_in in (("stop_reason", "stop_reason"), ("messageId", "id")):
            if msg.get(k_in) is not None:
                flags[k_out] = msg[k_in]
        usage = msg.get("usage")
        if isinstance(usage, dict) and usage:
            flags["usage"] = usage
            otd = usage.get("output_tokens_details")
            t_toks = otd.get("thinking_tokens") if isinstance(otd, dict) else None
            if t_toks is None:
                t_toks = usage.get("thinking_tokens")
            if isinstance(t_toks, (int, float)):
                flags["thinkingTokens"] = int(t_toks)
        return [dict(r, model=msg.get("model")) for r in
                message_rows(msg, "assistant", flags, base, tools, stats, None)]
    atts = []
    if not known:                               # rule 1: unknown type keeps the whole raw record
        return [dict(base, role="meta", kind="meta", content_json=strip_b64(rec, atts), attachments=atts,
                     flags=flags)]
    body = strip_b64({k: v for k, v in rec.items() if k not in ENVELOPE and k not in flags}, atts)
    if t == "attachment":
        a = rec.get("attachment") if isinstance(rec.get("attachment"), dict) else {}
        flags["attachment"] = {"type": a.get("type"), **{k: a[k] for k in ATT_FLAGS if a.get(k) is not None}}
        if a.get("type") == "prompt_snapshot":
            text = joined_text(a.get("systemPrompt"))
            return [dict(base, role="system", kind="system_prompt", text=text, content_json=body, attachments=atts,
                         flags=flags)]
        return [dict(base, role="meta", kind="context_injection", text=attachment_text(a), content_json=body,
                     attachments=atts, flags=flags)]
    text = rec.get(TEXT_FIELD.get(t, ""))
    if t == "progress" and isinstance(rec.get("data"), dict):
        flags["dataType"] = rec["data"].get("type")
    return [dict(base, role="system" if t == "system" else "meta", kind="meta",
                 text=text if isinstance(text, str) else None, content_json=body, attachments=atts, flags=flags)]


def audit_rows(rec, tools, stats):
    """One record of a Cowork audit.jsonl -> rows."""
    t = rec.get("type")
    stats["auditTypes"][t if not rec.get("subtype") else f"{t}/{rec['subtype']}"] += 1
    known = t in AUDIT_TYPES
    if not known:
        stats["unknownTypes"][f"audit:{t}"] += 1
    flags = {"stream": "audit", "type": t}
    for k in AUDIT_FLAGS:
        if rec.get(k) is not None:
            flags[k] = rec[k]
    if rec.get("tool_use_result") is not None:
        flags["tool_use_result"] = True
    base = dict(native_id=rec.get("uuid"), ts_utc=to_ts(rec.get("timestamp") or rec.get("_audit_timestamp")),
                is_subagent=rec.get("parent_tool_use_id") is not None)
    msg = rec.get("message")
    if t in ("user", "assistant") and isinstance(msg, dict):
        if t == "assistant":
            for k_out, k_in in (("stop_reason", "stop_reason"), ("messageId", "id")):
                if msg.get(k_in) is not None:
                    flags[k_out] = msg[k_in]
            usage = msg.get("usage")
            if isinstance(usage, dict) and usage:
                flags["usage"] = usage
                otd = usage.get("output_tokens_details")
                t_toks = otd.get("thinking_tokens") if isinstance(otd, dict) else None
                if t_toks is None:
                    t_toks = usage.get("thinking_tokens")
                if isinstance(t_toks, (int, float)):
                    flags["thinkingTokens"] = int(t_toks)
        rows = message_rows(msg, t, flags, base, tools, stats, rec.get("tool_use_result"),
                            injected=bool(rec.get("isSynthetic")))
        return [dict(r, model=msg.get("model")) for r in rows]
    atts = []
    body = strip_b64(rec if not known else {k: v for k, v in rec.items() if k not in ("uuid", "type", "timestamp")},
                     atts)
    text = next((rec[k] for k in AUDIT_TEXT if isinstance(rec.get(k), str) and rec[k]), None)
    if t == "system" and rec.get("subtype") == "permission_request":
        text = f"{rec.get('tool_name')}\n{json.dumps(rec.get('tool_input'), ensure_ascii=False)}"
    return [dict(base, role="system" if t == "system" else "meta", kind="meta", text=text, content_json=body,
                 attachments=atts, flags=flags, model=rec.get("model") if t == "system" else None)]


# ---------------------------------------------------------------------------------------------
# one file -> rows plus the facts used for the session's first event

def read_unit(path, stream, own_sid, stats):
    """Parse one JSONL file. Returns (rows, facts). Each row carries its line number and `own`:
    true when the record's sessionId is the session of this file."""
    rows, tools, seen = [], {}, collections.Counter()
    facts = dict(records=0, firstTs=None, lastTs=None, cwd=None, gitBranch=None, versions=[], sessionIds={},
                 entrypoints=collections.Counter(), models=collections.Counter(), titles={}, account=None)
    with open(path, "rb") as fh:
        for line_no, raw in enumerate(fh, 1):
            if not raw.strip():
                continue
            facts["records"] += 1
            try:
                rec = json.loads(raw)
            except ValueError:
                rec = None
            if not isinstance(rec, dict):       # keep the line as text so nothing is dropped
                stats["unparsedLines"].append(f"{lake_rel(path)}:{line_no}")
                rows.append(dict(role="meta", kind="meta", text=raw.decode("utf-8", "replace").rstrip("\r\n"),
                                 flags={"parseError": True}, line=line_no, own=False))
                continue
            out = audit_rows(rec, tools, stats) if stream == "audit" else record_rows(rec, own_sid, tools, stats)
            own = stream != "audit" and rec.get("sessionId") in (None, own_sid)
            raw_key = None
            if stream != "audit" and not rec.get("uuid"):   # no uuid: the line itself is the identity,
                digest = hashlib.md5(raw.rstrip(b"\r\n")).digest()   # paired with its repeat count in the file
                seen[digest] += 1
                raw_key = hashlib.md5(b"raw\x1f" + digest + str(seen[digest]).encode()).digest()
            for r in out:
                r["line"], r["own"], r["raw_key"] = line_no, own, raw_key
                if r.get("ts_utc") is not None:
                    if facts["firstTs"] is None or r["ts_utc"] < facts["firstTs"]:
                        facts["firstTs"] = r["ts_utc"]
                    if facts["lastTs"] is None or r["ts_utc"] > facts["lastTs"]:
                        facts["lastTs"] = r["ts_utc"]
                if r.get("model"):
                    facts["models"][r["model"]] += 1
            rows.extend(out)
            sid = rec.get("sessionId") or rec.get("session_id")
            if sid:
                facts["sessionIds"][sid] = facts["sessionIds"].get(sid, 0) + 1
            facts["cwd"] = facts["cwd"] or rec.get("cwd")
            facts["gitBranch"] = facts["gitBranch"] or rec.get("gitBranch")
            v = rec.get("version") or rec.get("claude_code_version")
            if isinstance(v, str) and v not in facts["versions"]:
                facts["versions"].append(v)
            if rec.get("entrypoint"):
                facts["entrypoints"][rec["entrypoint"]] += 1
            for k in ("customTitle", "aiTitle", "summary", "agentName", "slug"):
                if isinstance(rec.get(k), str) and (k != "summary" or rec.get("type") == "summary"):
                    facts["titles"][k] = rec[k]          # the last one written wins
            facts["account"] = rec.get("accountUuid") or rec.get("ownerAccountUuid") or facts["account"]
    return rows, facts


def client_of(entrypoints, desktop):
    if desktop:
        return "desktop"
    top = entrypoints.most_common(1)[0][0] if entrypoints else None
    return {"claude-desktop": "desktop", "local-agent": "desktop", "cli": "cli"}.get(
        top, "sdk" if top and top.startswith("sdk") else None)


def trim_meta(meta):
    """Desktop-app metadata for the session's first event, without bulky or credential-bearing keys."""
    keep, omitted = {}, []
    for k, v in meta.items():
        if k in META_DROP or len(json.dumps(v, default=str)) > 4000:
            omitted.append(k)
        else:
            keep[k] = v
    if omitted:
        keep["omittedKeys"] = sorted(omitted)
    return keep


def clean(s, stats):
    """Arrow needs valid UTF-8. A lone surrogate from a broken \\u escape becomes U+FFFD (counted)."""
    if s is None:
        return None
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        stats["surrogateFixes"] += 1
        return s.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


# ---------------------------------------------------------------------------------------------
# one session -> events

def write_session(job, w, stats, index):
    """Write all events of one session. `job` lists its files (`units`) in reading order."""
    product, sid = job["product"], job["session_id"]
    units = []
    for u in job["units"]:
        if u["stream"] == "meta":
            continue
        rows, facts = read_unit(u["path"], u["stream"], u.get("own_sid"), stats)
        units.append((u, rows, facts))
    transcripts = sorted([x for x in units if x[0]["stream"] == "transcript"],
                         key=lambda x: (x[2]["firstTs"] is None, x[2]["firstTs"], x[0]["path"]))
    units = transcripts + [x for x in units if x[0]["stream"] == "audit"]
    lead = transcripts[0][2] if transcripts else (units[0][2] if units else None)
    meta = job.get("meta") or {}
    desktop = job.get("desktop") or {}
    titles = {}
    for _, _, f in transcripts:
        titles.update(f["titles"])
    entry = collections.Counter()
    models = collections.Counter()
    for _, _, f in units:
        entry.update(f["entrypoints"])
        models.update(f["models"])
    title = (desktop.get("title") or meta.get("title") or job.get("title") or titles.get("customTitle")
             or titles.get("aiTitle") or (job.get("index") or {}).get("summary") or titles.get("summary"))
    first_ts = min((f["firstTs"] for _, _, f in units if f["firstTs"]), default=None)
    if first_ts is None:
        first_ts = to_ts(meta.get("createdAt") or desktop.get("createdAt"))
    cwd = (lead or {}).get("cwd") or meta.get("cwd") or desktop.get("cwd")
    host = job["host"] or host_of("", cwd)
    session = dict(
        product=product, client=client_of(entry, bool(desktop) or product == "cowork"),
        account=(meta.get("emailAddress") or job.get("account")
                 or next((f["account"] for _, _, f in units if f["account"]), None)),
        host=host, session_id=sid, session_title=clean(title, stats), parent_session_id=job.get("parent_session_id"),
    )
    head = {
        "sessionId": sid, "firstTs": first_ts.isoformat() if first_ts else None,
        "lastTs": max((f["lastTs"] for _, _, f in units if f["lastTs"]), default=None),
        "cwd": cwd, "gitBranch": (lead or {}).get("gitBranch"),
        "versions": sorted({v for _, _, f in units for v in f["versions"]}), "entrypoints": dict(entry),
        "titles": titles, "files": [{"lakePath": lake_rel(u["path"]), "stream": u["stream"], "records": f["records"],
                                     "copiesInLake": u.get("copies", 1), "sessionIds": f["sessionIds"]}
                                    for u, _, f in units],
    }
    if head["lastTs"]:
        head["lastTs"] = head["lastTs"].isoformat()
    for k in ("agent", "agentId", "workflow", "index"):
        if job.get(k):
            head[k] = job[k]
    if desktop:
        head["desktop"] = desktop
    if meta:
        head["cowork"] = trim_meta(meta)
    meta_path = next((u["path"] for u in job["units"] if u["stream"] == "meta"), None)
    head_path = meta_path or (units[0][0]["path"] if units else None)
    seq = 0
    w.add(event_id=eid(product, sid, "session"), seq=0, role="meta", kind="meta", ts_utc=first_ts,
          is_subagent=job["is_subagent"], model=models.most_common(1)[0][0] if models else meta.get("model"),
          content_json=clean(js(head), stats), cwd=cwd, lake_path=lake_rel(head_path) if head_path else None,
          locator="session", **session)
    if isinstance(meta.get("systemPrompt"), str):
        seq += 1
        w.add(event_id=eid(product, sid, "systemPrompt"), seq=seq, role="system", kind="system_prompt",
              ts_utc=to_ts(meta.get("createdAt")), is_subagent=False, text=clean(meta["systemPrompt"], stats),
              source_flags=js({"stream": "meta", "field": "systemPrompt"}), lake_path=lake_rel(meta_path),
              locator="systemPrompt", **session)
    for u, rows, facts in units:
        rel, tag = lake_rel(u["path"]), u["tag"]
        rank = ((facts["firstTs"] or first_ts).isoformat() if (facts["firstTs"] or first_ts) else "9",
                1 if job["is_subagent"] else 0, 1 if u["stream"] == "audit" else 0, sid, rel)
        for r in rows:
            seq += 1
            blk = r.get("blk")
            loc = f"line:{r['line']}" + (f"#{blk}" if blk is not None else "")
            event_id = eid(product, sid, tag, loc)
            flags = r.get("flags") or {}
            if u["stream"] == "transcript" and product == "cowork":
                flags = dict({"stream": "transcript"}, **flags)
            text = clean(r.get("text"), stats)
            cj = clean(js(r.get("content_json")), stats)
            key = r.get("raw_key")
            if r.get("native_id"):
                h = hashlib.md5((text if text is not None else cj or "").encode()).digest()
                key = hashlib.md5(f"{r['native_id']}\x1f{blk}\x1f{r['kind']}\x1f".encode() + h).digest()
            if key:
                index.append((key, event_id, 0 if r["own"] else 1, rank, r["line"], w.name))
            w.add(event_id=event_id, seq=seq, native_id=r.get("native_id"),
                  parent_native_id=r.get("parent_native_id"), ts_utc=r.get("ts_utc"), role=r["role"], kind=r["kind"],
                  is_subagent=bool(job["is_subagent"] or r.get("is_subagent")), model=r.get("model"), text=text,
                  content_json=cj, attachments=clean(js(r.get("attachments")), stats),
                  source_flags=clean(js(flags), stats), cwd=clean(r.get("cwd"), stats), git_branch=r.get("git_branch"),
                  lake_path=rel, locator=loc, **session)
    stats["sessions"][product] += 1


def new_stats():
    return dict(types=collections.Counter(), auditTypes=collections.Counter(), unknownTypes=collections.Counter(),
                unknownBlocks=collections.Counter(), unparsedLines=[], surrogateFixes=0,
                sessions=collections.Counter())


def run_bin(args):
    product, idx, jobs, stage_dir = args
    w = EventWriter(product, name=f"{product}-b{idx:02d}", stage_dir=stage_dir, preserve_history=False)
    stats, index = new_stats(), []
    for job in jobs:
        write_session(job, w, stats, index)
    stats["events"] = w.close()
    return stats, index


# ---------------------------------------------------------------------------------------------
# planning: find files, pick copies, build jobs

def probe(path):
    """None when the file is not a Claude Code transcript, else its record count and first session id."""
    n, cc, sid = 0, False, None
    with open(path, "rb") as fh:
        for raw in fh:
            if not raw.strip():
                continue
            n += 1
            if n <= 20:
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(r, dict):
                    continue
                t = r.get("type")
                if (isinstance(r.get("sessionId"), str) and ("uuid" in r or "parentUuid" in r or "leafUuid" in r
                                                             or t in SNIFF_TYPES)) \
                        or (t in ("summary", "file-history-snapshot") and ("leafUuid" in r or "snapshot" in r)):
                    cc = True
                sid = sid or r.get("sessionId")
            elif not cc:
                return None
    return {"records": n, "sid": sid} if cc else None


def count_records(path):
    with open(path, "rb") as fh:
        return sum(1 for raw in fh if raw.strip())


def line_hashes(path):
    with open(path, "rb") as fh:
        return [hashlib.md5(raw.rstrip(b"\r\n")).digest() for raw in fh if raw.strip()]


def choose(cands, pool_map):
    """cands: [{path, rel, records}]. Mark the winner and say how each other copy relates to it."""
    order = lambda c: (
        -c["records"],
        min((i for i, p in enumerate(ROOT_ORDER) if rel_in_snapshot(c["rel"]).startswith(p)), default=len(ROOT_ORDER)),
        tuple(-ord(ch) for ch in snapshot_of(c["path"])),
        c["rel"],
    )
    cands.sort(key=order)
    cands[0]["relation"] = "chosen"
    if len(cands) > 1:
        hashes = list(pool_map(line_hashes, [c["path"] for c in cands]))
        for c, h in zip(cands[1:], hashes[1:]):
            c["relation"] = ("identical" if h == hashes[0] else "prefix" if hashes[0][:len(h)] == h
                             else "notPrefix")
    return cands[0]


def load_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (ValueError, OSError):
        return None


def plan(pool_map):
    jsonl, desktop_meta, cowork_meta, audits, indexes = [], [], collections.defaultdict(list), \
        collections.defaultdict(list), []
    scan_roots = [RAW] if os.environ.get("AICORPUS_SNAPSHOT_ONLY") == "1" else [r for _, r in snapshot_roots()]
    for root, _, files in (x for base in scan_roots if os.path.isdir(base) for x in os.walk(base)):
        rel_root = rel_in_snapshot(root) + "/"
        for name in files:
            path = os.path.join(root, name)
            m = LOCAL_META_RE.match(name)
            if m and COWORK_ROOT_RE.search("/" + rel_root):
                cowork_meta[m.group(1)].append(path)
            elif m and DESKTOP_CODE_RE.search("/" + rel_root):
                desktop_meta.append(path)
            elif name == "audit.jsonl" and LOCAL_DIR_RE.search("/" + rel_root):
                audits[LOCAL_DIR_RE.search("/" + rel_root).group(1)].append(path)
            elif name == "sessions-index.json":
                indexes.append(path)
            elif name.endswith(".jsonl") and name not in SKIP_NAMES:
                jsonl.append(path)
    probes = list(pool_map(probe, jsonl))
    groups = collections.defaultdict(list)       # (local id or None, session id, subagent path or None) -> copies
    for path, p in zip(jsonl, probes):
        if not p:
            continue
        rel = lake_rel(path)
        stem = os.path.basename(rel)[:-6]
        m = re.search(r"/(local_[0-9a-f-]{36})/\.claude/projects/", "/" + rel)
        if "/subagents/" in rel:
            head, tail = rel.split("/subagents/", 1)
            key = (m and m.group(1), os.path.basename(head), tail[:-6])
        else:
            key = (m and m.group(1), stem if UUID_RE.match(stem) else (p["sid"] or stem), None)
        groups[key].append({"path": path, "rel": rel, "records": p["records"]})

    # desktop Code-tab metadata: newest copy per app session, looked up by Claude Code session id
    by_local = {}
    for path in desktop_meta:
        d = load_json(path)
        if isinstance(d, dict) and d.get("sessionId"):
            cur = by_local.get(d["sessionId"])
            if not cur or (d.get("lastActivityAt") or 0) > (cur.get("lastActivityAt") or 0):
                by_local[d["sessionId"]] = d
    desktop = {}
    for d in by_local.values():
        for cli in [d.get("cliSessionId")] + list(d.get("priorCliSessionIds") or []):
            if cli:
                desktop[cli] = d
    index_entries = {}
    for path in indexes:
        for e in (load_json(path) or {}).get("entries") or []:
            if e.get("sessionId"):
                index_entries[e["sessionId"]] = {k: e.get(k) for k in ("summary", "firstPrompt", "messageCount",
                                                                         "created", "modified")}

    copies = {"claudeCode": {}, "cowork": {}}
    jobs, used = [], set()
    cowork_units = collections.defaultdict(list)

    def note(product, name, cands, chosen):
        copies[product][name] = {"chosen": lake_rel(chosen["path"]),
                                 "candidates": [{"path": lake_rel(c["path"]), "records": c["records"],
                                                 "relation": c["relation"]} for c in cands]}

    for (local, parent, sub), cands in sorted(groups.items(), key=lambda kv: tuple(str(x) for x in kv[0])):
        win = choose(cands, pool_map)
        agent = load_json(win["path"][:-6] + ".meta.json") if sub else None
        if local:                               # inner transcript of a Cowork session
            note("cowork", f"{local}/transcript/{parent}" + (f"/subagents/{sub}" if sub else ""), cands, win)
            unit = dict(path=win["path"], stream="transcript", own_sid=parent, tag=f"t:{parent}:",
                        copies=len(cands))
            if not sub:
                cowork_units[local].append(unit)
                continue
            job = dict(product="cowork", session_id=f"{local}/{sub}", parent_session_id=local, is_subagent=True,
                       host=host_of(win["rel"]), units=[unit], agent=agent, agentId=sub.split("agent-")[-1],
                       title=(agent or {}).get("description") or (agent or {}).get("name"), cliParent=parent)
        else:
            sid = f"{parent}/{sub}" if sub else parent
            note("claudeCode", sid, cands, win)
            unit = dict(path=win["path"], stream="transcript", own_sid=parent, tag="", copies=len(cands))
            job = dict(product="claudeCode", session_id=sid, is_subagent=bool(sub), host=host_of(win["rel"]),
                       units=[unit], parent_session_id=parent if sub else None)
            if sub:
                wf = re.match(r"workflows/([^/]+)/", sub)
                job.update(agent=agent, agentId=sub.split("agent-")[-1], workflow=wf and wf.group(1),
                           title=(agent or {}).get("description") or (agent or {}).get("name"))
            else:
                d = desktop.get(parent)
                job.update(desktop=d and trim_meta(d), index=index_entries.get(parent))
                if d:                           # a fork or a spawned session names the app session it came from
                    src = d.get("forkedFromSessionId") or (d.get("spawnedFrom") or {}).get("sessionId")
                    if src:
                        job["parent_session_id"] = (by_local.get(src) or {}).get("cliSessionId") or src
        if job["session_id"] in used:           # same agent file name under two parents: keep ids distinct
            job["session_id"] += f"@{job.get('cliParent') or parent}"
        used.add(job["session_id"])
        jobs.append(job)

    # a subagent started by another subagent points at that subagent's session
    by_agent = {(j["parent_session_id"], j["agentId"]): j["session_id"] for j in jobs if j.get("agentId")}
    for j in jobs:
        pa_id = (j.get("agent") or {}).get("parentAgentId")
        if pa_id and (j["parent_session_id"], pa_id) in by_agent:
            j["parent_session_id"] = by_agent[(j["parent_session_id"], pa_id)]

    for local in sorted(set(cowork_units) | set(audits) | set(cowork_meta)):
        units, meta = list(cowork_units.get(local, [])), {}
        metas = [(load_json(p) or {}, p) for p in cowork_meta.get(local, [])]
        if metas:
            metas.sort(key=lambda x: (
                -(x[0].get("lastActivityAt") or 0),
                not rel_in_snapshot(x[1]).startswith("macLive/"),
                tuple(-ord(ch) for ch in snapshot_of(x[1])),
                x[1],
            ))
            meta = metas[0][0]
            units.insert(0, dict(path=metas[0][1], stream="meta", tag="meta:"))
            cands = [{"path": p, "records": 1, "relation": "chosen" if p == metas[0][1] else
                      ("identical" if m == meta else "older")} for m, p in metas]
            copies["cowork"][f"{local}/meta"] = {"chosen": lake_rel(metas[0][1]), "candidates": [
                {"path": lake_rel(c["path"]), "records": 1, "relation": c["relation"]} for c in cands]}
        if audits.get(local):
            cands = [{"path": p, "rel": lake_rel(p), "records": n}
                     for p, n in zip(audits[local], pool_map(count_records, audits[local]))]
            win = choose(cands, pool_map)
            note("cowork", f"{local}/audit", cands, win)
            units.append(dict(path=win["path"], stream="audit", tag="audit:", copies=len(cands)))
        some = next(u["path"] for u in units)
        jobs.append(dict(product="cowork", session_id=local, is_subagent=False,
                         host=host_of(lake_rel(some)), units=units, meta=meta))
        for j in jobs:                          # subagents of this Cowork session share its login
            if j.get("parent_session_id") == local or j["session_id"].startswith(local + "/"):
                j["account"] = meta.get("emailAddress")
    info = {"jsonlSeen": len(jsonl), "transcriptFiles": sum(len(v) for v in groups.values()),
            "desktopMetaFiles": len(desktop_meta), "desktopSessions": len(by_local),
            "desktopSessionsWithTranscript": sum(1 for j in jobs if j.get("desktop"))}
    return jobs, copies, info


def bins(jobs, n):
    """Spread sessions over n writers, biggest first, so the writers finish together."""
    size = lambda j: sum(os.path.getsize(u["path"]) for u in j["units"])
    out = [[0, []] for _ in range(n)]
    for j in sorted(jobs, key=size, reverse=True):
        b = min(out, key=lambda x: x[0])
        b[0] += size(j)
        b[1].append(j)
    return [b[1] for b in out if b[1]]


def mark_replays(args):
    """Add `replayed: true` to source_flags of the given events in one Parquet file."""
    path, ids = args
    table = pq.read_table(path)
    mask = pc.is_in(table["event_id"], value_set=pa.array(ids)).to_pylist()
    if not any(mask):
        return 0
    flags = table["source_flags"].to_pylist()
    for i, hit in enumerate(mask):
        if hit:
            flags[i] = js(dict(json.loads(flags[i]) if flags[i] else {}, replayed=True))
    table = table.set_column(table.schema.get_field_index("source_flags"), "source_flags",
                             pa.array(flags, type=pa.string()))
    pq.write_table(table, path, compression="zstd", compression_level=6, row_group_size=5000)
    return sum(mask)


def main():
    os.makedirs(REPORTS, exist_ok=True)
    stage_dirs = {}
    for product in ("claudeCode", "cowork"):
        sdir = os.path.join(EVENTS_DIR, f"product={product}", f".stage-run-{os.getpid()}")
        os.makedirs(sdir, exist_ok=True)
        stage_dirs[product] = sdir
    with ProcessPoolExecutor(WORKERS) as pool:
        pool_map = lambda fn, items: pool.map(fn, items, chunksize=max(1, len(items) // (WORKERS * 8)))
        jobs, copies, info = plan(pool_map)
        work = []
        for product, n in (("claudeCode", WORKERS * 2), ("cowork", 4)):
            mine = [j for j in jobs if j["product"] == product]
            work += [(product, i, b, stage_dirs[product]) for i, b in enumerate(bins(mine, n))]
        print(f"[claudeCode] {len(jobs)} sessions planned from {info['transcriptFiles']} transcript files; "
              f"{len(work)} writers", flush=True)
        total, groups = new_stats(), collections.defaultdict(list)
        total["events"] = collections.Counter()
        for (product, _, _, _), (stats, index) in zip(work, pool.map(run_bin, work)):
            for k in ("types", "auditTypes", "unknownTypes", "unknownBlocks", "sessions"):
                total[k].update(stats[k])
            total["unparsedLines"] += stats["unparsedLines"]
            total["surrogateFixes"] += stats["surrogateFixes"]
            total["events"][product] += stats["events"]
            for key, event_id, not_own, rank, line, part in index:
                groups[key].append((not_own, rank, line, event_id, part))
        # rule 10: every copy of a message except the first-ranked one is a replay
        replay, where = collections.defaultdict(list), collections.Counter()
        for copies_of in groups.values():
            if len(copies_of) < 2:
                continue
            copies_of.sort()
            kept = copies_of[0][1]
            for not_own, rank, line, event_id, part in copies_of[1:]:
                replay[part].append(event_id)
                where[(part.split("-b")[0], "otherSession" if rank[3] != kept[3] else
                       "sameFile" if rank[4] == kept[4] else "otherFileOfSameSession")] += 1
        tasks = []
        for part, ids in replay.items():
            product = part.split("-b")[0]
            d = stage_dirs[product]
            tasks += [(os.path.join(d, f), ids) for f in sorted(os.listdir(d)) if f.startswith(part + "-")]
        marked = sum(pool.map(mark_replays, tasks))
    for product in ("claudeCode", "cowork"):
        commit_product_batches(product, stage_dirs[product], prefix=f"{product}-b", preserve_history=True)

    several = lambda p, test: sum(1 for k, v in copies[p].items() if len(v["candidates"]) > 1 and test(k))
    multi = {"claudeCode": {"mainSessions": several("claudeCode", lambda k: "/" not in k),
                            "subagentLogs": several("claudeCode", lambda k: "/" in k)},
             "cowork": {"files": several("cowork", lambda k: True),
                        "sessions": len({k.split("/")[0] for k, v in copies["cowork"].items()
                                         if len(v["candidates"]) > 1})}}
    rel = collections.Counter(c["relation"] for prod in copies.values() for v in prod.values()
                              for c in v["candidates"])
    summary = {
        "sessions": dict(total["sessions"]), "events": dict(total["events"]),
        "sessionsWithSeveralCopies": multi, "copyRelations": dict(rel),
        "shorterCopiesNotPrefix": rel.get("notPrefix", 0),
        "replayedEvents": {"marked": marked, **{f"{p}:{k}": n for (p, k), n in sorted(where.items())}},
        "recordTypes": dict(total["types"].most_common()), "auditRecordTypes": dict(total["auditTypes"].most_common()),
        "unknownRecordTypes": dict(total["unknownTypes"].most_common()),
        "unknownAssistantBlocks": dict(total["unknownBlocks"]),
        "unparsedLines": total["unparsedLines"], "surrogateFixes": total["surrogateFixes"], "discovery": info,
    }
    with open(os.path.join(REPORTS, "claudeCodeCopies.json"), "w", encoding="utf-8") as fh:
        json.dump({"summary": {k: summary[k] for k in ("sessionsWithSeveralCopies", "copyRelations",
                                                       "shorterCopiesNotPrefix")}, **copies}, fh, indent=1)
    with open(os.path.join(REPORTS, "claudeCodeRun.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1, default=str)
    print(json.dumps({k: v for k, v in summary.items() if k not in ("recordTypes", "auditRecordTypes")},
                     indent=1, default=str))
    return summary


if __name__ == "__main__":
    main()
