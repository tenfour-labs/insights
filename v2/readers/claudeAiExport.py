"""claude.ai account exports (chats, Claude Design chats, projects, memories) -> events.

Raw shape. Each export has `users.json` (the account), `conversations.json` (a list of
conversations, each with `chat_messages`), project files, design chats, and memories.
Newer exports split these into category zips (`projects-000.zip`, ...) and move memories
to `memories/<account>.json` plus `reflections/<account>.json`.

A chat message has `sender` (human | assistant), `text`, a `content` list of typed blocks,
`attachments` (pasted or uploaded files with extracted text), `files`, and
`parent_message_uuid`. Edits and retries make sibling branches under one parent; the
export does not say which leaf the user last saw, so the main path is the walk up from
the most recently created leaf.

The `text` field of an assistant message is a rendering of its blocks (text blocks plus
tool inputs plus "This block is not supported" placeholders), so the reader emits the
blocks and does not store that field. For a human message the `text` field equals the
text blocks joined with "\n"; the reader emits the joined blocks.

Copies. The lake holds several exports of one account (and byte copies of each export in
staging folders, zips, and a tarball). A conversation, design chat, or project is emitted
once, from the newest export that has it. Byte-identical copies are not parsed twice.
The choice list goes to warehouse/reports/claudeAiExportCopies.json.

Run:  cd v2 && uv run python readers/claudeAiExport.py           (read + write)
      cd v2 && uv run python readers/claudeAiExport.py --check   (contract checks)
"""
import collections, glob, hashlib, json, os, random, re, sys, tarfile, zipfile

from common import EVENTS_DIR, RAW, ROOT, EventWriter, eid, js, lake_rel, to_ts

NAME = "claudeAiExport"
REPORT = os.path.join(ROOT, "warehouse/reports", f"{NAME}Copies.json")
EXP = os.path.join(RAW, "gathered/claudeHistoryReview/exports")
ARC = os.path.join(RAW, "exportArchives")
SKIP_PREFIX = ("claude_code_cloud/", "frames/")          # other readers / design file versions
SKIP_NAMES = {".DS_Store", "login_history.json"}
LONE = re.compile("[\ud800-\udfff]")
SENTINEL_ROOT = "00000000-0000-4000-8000-000000000000"


# ---------------------------------------------------------------- copies of an export
class DirCopy:
    def __init__(self, root):
        self.root, self.label = root, lake_rel(root)
        self.names = sorted(os.path.relpath(os.path.join(d, f), root)
                            for d, _, fs in os.walk(root) for f in fs)

    def read(self, name):
        with open(os.path.join(self.root, name), "rb") as f:
            return f.read()

    def path(self, name):
        return lake_rel(os.path.join(self.root, name))


class ZipCopy:
    def __init__(self, zips):
        self.label = ", ".join(lake_rel(z) for z in zips)
        self.where = {}
        for z in zips:
            with zipfile.ZipFile(z) as zf:
                for n in zf.namelist():
                    if not n.endswith("/"):
                        key = n if n not in self.where else f"{os.path.basename(z)}//{n}"
                        self.where[key] = (z, n)
        self.names = sorted(self.where)

    def read(self, name):
        z, inner = self.where[name]
        with zipfile.ZipFile(z) as zf:
            return zf.read(inner)

    def path(self, name):
        z, inner = self.where[name]
        return f"{lake_rel(z)}!{inner}"


class TarCopy:
    def __init__(self, tar, prefix):
        self.tar, self.prefix, self.label = tar, prefix, f"{lake_rel(tar)}!{prefix}"
        with tarfile.open(tar) as t:
            self.names = sorted(m.name[len(prefix):] for m in t.getmembers()
                                if m.isfile() and m.name.startswith(prefix))

    def read(self, name):
        with tarfile.open(self.tar) as t:
            return t.extractfile(self.prefix + name).read()

    def path(self, name):
        return f"{lake_rel(self.tar)}!{self.prefix}{name}"


def _orig_zip_name(zpath):
    return os.path.basename(zpath).split("__")[-1]


def _snap_date_prefix(snap):
    m = re.match(r"^(20\d{2})(\d{2})(\d{2})", snap or "")
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else (snap or "0000-00-00")


def _dynamic_export_group(zpath, base_root=None):
    """Group split category zips belonging to one per-account export folder into one ZipCopy."""
    rel = lake_rel(zpath, root=base_root)
    parts = rel.split("/")
    snap = parts[1] if len(parts) >= 2 and parts[0] == "raw" else "snap"
    base = os.path.basename(zpath)
    parent = os.path.dirname(zpath)
    parent_name = os.path.basename(parent)
    if parent_name != "anthropicAccountExports":
        return (snap, parent), f"{_snap_date_prefix(snap)}:{snap}:{parent_name}"
    if "__" in base:
        prefix, orig = base.rsplit("__", 1)
        # Flattened per-account folder: Downloads__exports20261213__anthropic__fargradient__conversations-000.zip
        if prefix != "Downloads" and ("__anthropic__" in prefix or prefix.count("__") >= 2):
            acct_hint = prefix.split("__")[-1]
            return (snap, prefix), f"{_snap_date_prefix(snap)}:{snap}:{acct_hint}"
    # Standalone monolithic zip sitting directly under Downloads/
    return (snap, base), f"{_snap_date_prefix(snap)}:{snap}:{_orig_zip_name(zpath)}"


def discover_dynamic_exports(base_root=None):
    """Discover dynamic multi-account Anthropic exports across all snapshots (newest first)."""
    root = base_root or ROOT
    patterns = [
        os.path.join(root, "lake/raw/*/exportArchives/anthropicAccountExports/*.zip"),
        os.path.join(root, "lake/raw/*/exportArchives/anthropicAccountExports/**/*.zip"),
        os.path.join(root, "lake/raw/*/exportArchives/downloadedExports/*.zip"),
        os.path.join(root, "lake/raw/*/exportArchives/downloadedExports/**/*.zip"),
    ]
    dyn_zips = sorted(set(p for pat in patterns for p in glob.glob(pat, recursive=True)), reverse=True)
    dyn_zips = [
        z for z in dyn_zips
        if not _orig_zip_name(z).startswith(("frames-", "claude_code_cloud-", "claude-memory-"))
    ]
    grouped = collections.OrderedDict()
    labels = {}
    for zp in dyn_zips:
        gkey, glabel = _dynamic_export_group(zp, base_root=root)
        grouped.setdefault(gkey, []).append(zp)
        labels[gkey] = glabel

    out = []
    for gkey, zlist in grouped.items():
        zc = ZipCopy(sorted(zlist))
        if not any(category(n) in ("conversations", "design", "projects", "memories", "reflections", "artifacts", "users")
                   for n in zc.names):
            continue
        out.append((labels[gkey], [zc]))
    return out


def exports():
    """Every export in the lake, newest first. Dynamically discovers multi-account zips captured in any snapshot."""
    found = discover_dynamic_exports(ROOT)

    rawz = [z for z in sorted(glob.glob(os.path.join(EXP, "anthropicJday20261110raw/*.zip")))
            if not _orig_zip_name(z).startswith(("frames-", "claude_code_cloud-"))]
    found.extend([
        ("2026-11-10", [DirCopy(os.path.join(EXP, "anthropicJday20261110")), ZipCopy(rawz),
                        ZipCopy([os.path.join(ARC, "anthropicJdayConversations20261110.zip")])]),
        ("2026-07-08", [DirCopy(os.path.join(EXP, "anthropicJday20260708")),
                        ZipCopy([os.path.join(ARC, "anthropicJday20260708.zip")])]),
        ("2026-06-20", [ZipCopy([os.path.join(ARC, "anthropicJday20260620.zip")]),
                        DirCopy(os.path.join(ARC, "jobopsMiningExports/anthropic-export/batch-2026-06-20")),
                        DirCopy(os.path.join(RAW, "augustStaging/g5Exports/g5-exports/anthropic-export/batch-2026-06-20"))]),
        ("2026-06-11", [DirCopy(os.path.join(EXP, "anthropicDarrellday720260611")),
                        DirCopy(glob.glob(os.path.join(ARC, "dataImports/data-*-batch-0000"))[0])]),
        ("2026-04-16", [TarCopy(os.path.join(ARC, "preStrip20260420/claude-ai-export.tar.gz"),
                                "raw/CLAUDE-AI_USER-DATA-EXPORT_DARRELLS-DATA_20260416/")]),
    ])
    return found


class SafeWriter(EventWriter):
    """Parquet needs valid UTF-8. A few source strings hold a lone UTF-16 surrogate (half an
    emoji); each is replaced by U+FFFD and the event gets source_flags.loneSurrogatesReplaced."""
    fixed = 0

    def add(self, **row):
        n = 0
        for k, v in row.items():
            if isinstance(v, str):
                try:
                    v.encode("utf-8")
                except UnicodeEncodeError:
                    row[k], c = LONE.subn("\ufffd", v); n += c
        if n:
            f = json.loads(row.get("source_flags") or "{}"); f["loneSurrogatesReplaced"] = n
            row["source_flags"] = js(f); SafeWriter.fixed += n
        super().add(**row)


def category(name):
    inner = name.split("//", 1)[-1]
    if os.path.basename(inner).startswith("._"):           # macOS resource-fork files inside the tarball
        return None
    if inner.startswith(SKIP_PREFIX) or os.path.basename(inner) in SKIP_NAMES or not inner.endswith(".json"):
        return None
    if inner == "conversations.json": return "conversations"
    if inner.startswith("design_chats/"): return "design"
    if inner.startswith("projects/") or inner == "projects.json": return "projects"
    if inner.startswith("memories/") or inner == "memories.json": return "memories"
    if inner.startswith("reflections/"): return "reflections"
    if inner.startswith("artifacts/"): return "artifacts"
    if inner == "users.json": return "users"
    return "other"


# ---------------------------------------------------------------- chat conversations
def tool_result_text(content):
    if isinstance(content, str):
        return content
    out = []
    for c in content or []:
        if isinstance(c, dict) and c.get("type") == "text":
            out.append(c.get("text") or "")
        elif isinstance(c, dict) and c.get("type") == "knowledge":   # web search hits
            out.append("\n".join(x for x in (c.get("title"), c.get("url"), c.get("text")) if x))
        else:
            out.append(json.dumps(c, ensure_ascii=False))
    return "\n".join(out)


PLAIN_TEXT_KEYS = {"type", "text", "start_timestamp", "stop_timestamp", "flags", "citations"}


def thinking_block_text(b):
    """Return (text, text_source) for a claude.ai thinking block without modifying content_json."""
    raw = b.get("thinking")
    if isinstance(raw, str) and raw.strip():
        return raw, None
    summaries = b.get("summaries")
    if isinstance(summaries, list):
        parts = []
        for item in summaries:
            if isinstance(item, dict) and isinstance(item.get("summary"), str) and item["summary"].strip():
                parts.append(item["summary"].strip())
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        if parts:
            return "\n".join(parts), "summaries"
    return raw, None


def main_path(msgs):
    ids = {m["uuid"]: m for m in msgs}
    if not any(m.get("parent_message_uuid") for m in msgs):
        return set(ids), "flat"
    has_child = {m.get("parent_message_uuid") for m in msgs}
    leaves = [(m.get("created_at") or "", i, m["uuid"]) for i, m in enumerate(msgs) if m["uuid"] not in has_child]
    leaf = max(leaves)[2] if leaves else None
    path, n = set(), leaf
    while n in ids and n not in path:
        path.add(n); n = ids[n].get("parent_message_uuid")
    return path, "walk up from the newest leaf"


def is_empty(m):
    return not (m.get("content") or m.get("text") or m.get("attachments") or m.get("files"))


def emit_conversation(w, conv, ci, account, export, path_of, stats, fills):
    cid = conv["uuid"]
    msgs = conv.get("chat_messages") or []
    on_main, rule = main_path(msgs)
    branched = len(on_main) < len(msgs)
    base = dict(account=account, host="export", session_id=cid, session_title=conv.get("name"),
                is_subagent=False, lake_path=path_of)
    w.add(event_id=eid("claudeAi", cid, "meta"), seq=0, role="meta", kind="meta", on_main_path=True,
          ts_utc=to_ts(conv.get("created_at")), locator=f"[{ci}]",
          content_json=js({"summary": conv.get("summary") or None, "created_at": conv.get("created_at"),
                           "updated_at": conv.get("updated_at"), "account": conv.get("account"),
                           "export": export, "messages": len(msgs), "branched": branched,
                           "mainPathRule": rule}), **base)
    seq = 0
    for mi, m in enumerate(msgs):
        mid, sender = m["uuid"], m.get("sender")
        role = {"human": "user", "assistant": "assistant"}.get(sender, sender or "meta")
        parent = m.get("parent_message_uuid")
        common = dict(native_id=mid, parent_native_id=parent if parent and parent != SENTINEL_ROOT else None,
                      on_main_path=mid in on_main, **base)
        mts = to_ts(m.get("created_at"))
        loc = f"[{ci}].chat_messages[{mi}]"
        fill = fills.get((cid, mid)) if is_empty(m) else None
        if fill:                         # empty here, full in an older export: use that copy of this message
            fexp, fpath, fci, fmi, m = fill
            loc, common["lake_path"] = f"[{fci}].chat_messages[{fmi}]", fpath
            stats["filled"][(fexp, sender)] += 1
        blocks = m.get("content") or []
        events = []                      # (blockIndex, row dict) in order
        if sender == "human":
            tb = [(i, b) for i, b in enumerate(blocks) if b.get("type") == "text"]
            att = [dict(type="attachment", **a) for a in m.get("attachments") or []]
            att += [dict(type="file", **f) for f in m.get("files") or []]
            att += [dict(b) for b in blocks if b.get("type") in ("image", "document")]
            joined = "\n".join(b.get("text") or "" for _, b in tb)
            flags = {"sender": sender}
            if m.get("text") and m["text"] != joined:
                flags["messageText"] = m["text"]           # only "\n" on tool-result-only messages
            if tb:
                extra = [b for _, b in tb if set(b) - PLAIN_TEXT_KEYS or b.get("citations") or b.get("flags")]
                events.append((tb[0][0], dict(kind="message", text=joined, ts_utc=to_ts(tb[0][1].get("start_timestamp")) or mts,
                                              attachments=js(att), content_json=js(extra), source_flags=js(flags))))
            elif att or not any(b.get("type") in ("tool_result", "injected_prompt_block") for b in blocks):
                if not att and not blocks:
                    flags["empty"] = True
                events.append(("msg", dict(kind="message", text=m.get("text") or None, ts_utc=mts,
                                           attachments=js(att), source_flags=js(flags))))
            for i, b in enumerate(blocks):
                t = b.get("type")
                if t in ("text", "image", "document"):
                    continue
                stats["blocks"][(sender, t)] += 1
                if t == "injected_prompt_block":
                    events.append((i, dict(kind="context_injection", text=b.get("prompt"), ts_utc=to_ts(b.get("start_timestamp")) or mts,
                                           content_json=js(b), source_flags=js({"blockType": t, "injection_source": b.get("injection_source"),
                                                                                "initial_turn_only": b.get("initial_turn_only")}))))
                elif t == "tool_result":
                    events.append((i, dict(kind="tool_result", text=tool_result_text(b.get("content")),
                                           ts_utc=to_ts(b.get("start_timestamp")) or mts, content_json=js(b),
                                           source_flags=js({"blockType": t, "tool": b.get("name"), "is_error": b.get("is_error") or None}))))
                else:
                    stats["unknown"][(sender, t)] += 1
                    events.append((i, dict(kind="meta", text=None, ts_utc=mts, content_json=js(b),
                                           source_flags=js({"blockType": t, "unknownType": True}))))
            for _, b in tb:
                stats["blocks"][(sender, "text")] += 1
            for b in blocks:
                if b.get("type") in ("image", "document"):
                    stats["blocks"][(sender, b["type"])] += 1
        else:
            if not blocks:
                events.append(("msg", dict(kind="message", text=m.get("text") or None, ts_utc=mts,
                                           source_flags=js({"sender": sender, "empty": True} if not m.get("text") else {"sender": sender}))))
            for i, b in enumerate(blocks):
                t = b.get("type")
                stats["blocks"][(sender, t)] += 1
                bts = to_ts(b.get("start_timestamp")) or mts
                if t == "text":
                    more = set(b) - PLAIN_TEXT_KEYS or b.get("citations") or b.get("flags")
                    events.append((i, dict(kind="message", text=b.get("text"), ts_utc=bts, content_json=js(b) if more else None,
                                           source_flags=js({"sender": sender}))))
                elif t == "thinking":
                    t_text, t_src = thinking_block_text(b)
                    t_flags = {
                        "sender": sender,
                        "blockType": t,
                        **{k: b[k] for k in ("cut_off", "truncated", "hidden", "thinking_hidden") if b.get(k)},
                    }
                    if t_src:
                        t_flags["textSource"] = t_src
                    events.append((i, dict(kind="thinking", text=t_text, ts_utc=bts, content_json=js(b),
                                           source_flags=js(t_flags))))
                elif t == "redacted_thinking":
                    t_flags = {
                        "sender": sender,
                        "blockType": t,
                        "redacted": True,
                        **{k: b[k] for k in ("cut_off", "truncated", "hidden", "thinking_hidden") if b.get(k)},
                    }
                    events.append((i, dict(kind="thinking", text=b.get("thinking") or b.get("text") or "", ts_utc=bts,
                                           content_json=js(b), source_flags=js(t_flags))))
                elif t == "tool_use":
                    events.append((i, dict(kind="tool_call", text=f"{b.get('name')}\n{json.dumps(b.get('input'), ensure_ascii=False)}",
                                           ts_utc=bts, content_json=js(b),
                                           source_flags=js({k: v for k, v in {"sender": sender, "blockType": t, "tool": b.get("name"),
                                                            "integration_name": b.get("integration_name"), "tool_origin": b.get("tool_origin"),
                                                            "is_mcp_app": b.get("is_mcp_app") or None, "hidden_in_chat": b.get("hidden_in_chat") or None}.items() if v is not None}))))
                elif t == "tool_result":
                    events.append((i, dict(kind="tool_result", text=tool_result_text(b.get("content")), ts_utc=bts, content_json=js(b),
                                           source_flags=js({k: v for k, v in {"sender": sender, "blockType": t, "tool": b.get("name"),
                                                            "is_error": b.get("is_error") or None, "tool_origin": b.get("tool_origin")}.items() if v is not None}))))
                elif t == "voice_note":
                    events.append((i, dict(kind="message", text=b.get("text"), ts_utc=bts, content_json=js(b),
                                           source_flags=js({"sender": sender, "blockType": t}))))
                elif t == "token_budget":
                    events.append((i, dict(kind="meta", text=None, ts_utc=bts, content_json=js(b),
                                           source_flags=js({"sender": sender, "blockType": t}))))
                else:
                    stats["unknown"][(sender, t)] += 1
                    events.append((i, dict(kind="meta", text=None, ts_utc=bts, content_json=js(b),
                                           source_flags=js({"sender": sender, "blockType": t, "unknownType": True}))))
        if sender == "human":
            events.sort(key=lambda e: -1 if e[0] == "msg" else e[0])
        for bi, row in events:
            seq += 1
            if fill:
                row["source_flags"] = js({**json.loads(row.get("source_flags") or "{}"), "filledFromExport": fexp})
            w.add(event_id=eid("claudeAi", cid, mid, bi), seq=seq, role=role,
                  locator=f"{loc}" if bi == "msg" else f"{loc}.content[{bi}]", **row, **common)
            stats["events"] += 1


# ---------------------------------------------------------------- design chats
def emit_design(w, d, account, export, path_of, stats):
    sid = d["uuid"]
    msgs = d.get("messages") or []
    base = dict(account=account, host="export", session_id=sid, session_title=d.get("title"), is_subagent=False,
                lake_path=path_of, on_main_path=True)
    w.add(event_id=eid("claudeDesign", sid, "meta"), seq=0, role="meta", kind="meta", ts_utc=to_ts(d.get("created_at")),
          locator="$", content_json=js({"project": d.get("project"), "created_at": d.get("created_at"),
                                        "updated_at": d.get("updated_at"), "export": export, "messages": len(msgs)}), **base)
    seq = 0
    for mi, m in enumerate(msgs):
        c = m.get("content") if isinstance(m.get("content"), dict) else {"content": m.get("content")}
        role = m.get("role") or c.get("role") or "meta"
        mid = m.get("uuid") or c.get("id")
        mts = to_ts(c.get("timestamp") or m.get("created_at"))
        loc = f"$.messages[{mi}]"
        kindflag = c.get("kind")
        flags = {k: c[k] for k in ("kind", "pill", "authorName", "authorAccountUuid", "turnInputTokens") if c.get(k) not in (None, "", [], {})}
        extra = {k: c[k] for k in ("questionRecord", "questionReceipt", "turnChanges") if c.get(k)}
        blocks = c.get("contentBlocks") or []
        rows = []
        if blocks:
            for i, b in enumerate(blocks):
                t = b.get("type"); stats["designBlocks"][(role, t)] += 1
                if t == "text":
                    rows.append((i, role, dict(kind="message", text=b.get("text"))))
                elif t == "thinking":
                    rows.append((i, role, dict(kind="thinking", text=b.get("text"), content_json=js(b))))
                elif t == "tool_call":
                    tc = b.get("toolCall") or {}
                    tf = {"tool": tc.get("name"), **({"serverSide": tc["serverSide"]} if "serverSide" in tc else {})}
                    rows.append((i, role, dict(kind="tool_call", text=f"{tc.get('name')}\n{json.dumps(tc.get('input'), ensure_ascii=False)}",
                                               content_json=js({k: v for k, v in tc.items() if k != "output"}), source_flags=js(tf))))
                    if "output" in tc:
                        out = tc["output"]
                        rows.append((f"{i}.out", role, dict(kind="tool_result", text=out if isinstance(out, str) else json.dumps(out, ensure_ascii=False),
                                                            content_json=None if isinstance(out, str) else js(out), source_flags=js(tf))))
                elif t == "user_interjection":
                    msg = b.get("message")
                    txt = msg if isinstance(msg, str) else (msg or {}).get("content") if isinstance((msg or {}).get("content"), str) else None
                    rows.append((i, "user", dict(kind="message", text=txt, content_json=js(b),
                                                 source_flags=js({"blockType": t, "containerRole": role}))))
                elif t == "error":
                    rows.append((i, role, dict(kind="meta", text=b.get("message") if isinstance(b.get("message"), str) else None,
                                               content_json=js(b), source_flags=js({"blockType": t}))))
                else:
                    stats["unknown"][("design:" + role, t)] += 1
                    rows.append((i, role, dict(kind="meta", content_json=js(b), source_flags=js({"blockType": t, "unknownType": True}))))
            # c["content"] on these messages is the text blocks concatenated; not stored twice
        else:
            text = c.get("content") if isinstance(c.get("content"), str) else None
            cj = None if isinstance(c.get("content"), str) else js(c.get("content"))
            if not text and kindflag == "question-record":
                text = json.dumps((c.get("questionRecord") or {}).get("spec"), ensure_ascii=False)
            if not text and kindflag == "question-receipt":
                text = json.dumps((c.get("questionReceipt") or {}).get("payload"), ensure_ascii=False)
            kind = "compaction_summary" if kindflag == "chat-summary" else "message"
            rows.append(("msg", role, dict(kind=kind, text=text or None, content_json=cj,
                                           attachments=js([dict(a) for a in c.get("attachments") or []]))))
            stats["designBlocks"][(role, kindflag or "plain")] += 1
        for n, (bi, r, row) in enumerate(rows):
            seq += 1
            f = dict(flags)
            f.update(json.loads(row.pop("source_flags", None) or "{}"))
            cj = row.pop("content_json", None)
            if n == 0 and extra:
                cj = js({"message": extra, **({"block": json.loads(cj)} if cj else {})})
            w.add(event_id=eid("claudeDesign", sid, mid, bi), seq=seq, role=r, native_id=mid,
                  ts_utc=mts, locator=loc if bi == "msg" else f"{loc}.content.contentBlocks[{str(bi).split('.')[0]}]",
                  source_flags=js(f), content_json=cj, **row, **base)
            stats["designEvents"] += 1


# ---------------------------------------------------------------- projects, memories, artifacts
def emit_project(w, p, account, export, path_of, locator):
    sid = f"project:{p['uuid']}"
    base = dict(account=account, host="export", session_id=sid, session_title=p.get("name"), is_subagent=False,
                lake_path=path_of, on_main_path=True)
    docs = p.get("docs") or []
    w.add(event_id=eid("claudeAi", sid, "meta"), seq=0, role="meta", kind="meta", ts_utc=to_ts(p.get("created_at")),
          locator=locator, content_json=js({k: p.get(k) for k in ("uuid", "name", "description", "is_private", "is_starter_project",
                                                                  "created_at", "updated_at", "creator")} | {"export": export, "docs": len(docs)}), **base)
    seq, n_user = 0, 0
    if p.get("prompt_template"):
        seq += 1; n_user += 1
        w.add(event_id=eid("claudeAi", sid, "prompt_template"), seq=seq, role="user", kind="context_injection",
              native_id="prompt_template", text=p["prompt_template"], ts_utc=to_ts(p.get("updated_at")),
              source_flags=js({"projectPrompt": True}), locator=f"{locator}.prompt_template", **base)
    for di, d in enumerate(docs):
        seq += 1; n_user += 1
        w.add(event_id=eid("claudeAi", sid, d.get("uuid") or di), seq=seq, role="user", kind="context_injection",
              native_id=d.get("uuid"), text=d.get("content"), ts_utc=to_ts(d.get("created_at")),
              content_json=js({k: v for k, v in d.items() if k != "content"}),
              source_flags=js({"projectDoc": True, "filename": d.get("filename")}), locator=f"{locator}.docs[{di}]", **base)
    return n_user


def memory_items(obj, export, path_of):
    """Yield (key, text, ts, extra) for one memories file (old list form or new dict form)."""
    for i, mem in enumerate(obj if isinstance(obj, list) else [obj]):
        pre = f"[{i}]" if isinstance(obj, list) else "$"
        if mem.get("conversations_memory"):
            yield "conversations_memory", mem["conversations_memory"], None, {}, f"{pre}.conversations_memory"
        for pid, txt in (mem.get("project_memories") or {}).items():
            yield f"project:{pid}", txt, None, {"projectId": pid}, f"{pre}.project_memories.{pid}"
        for fi, f in enumerate(mem.get("memory_files") or []):
            yield f"file:{f.get('path')}", f.get("content"), f.get("updated_at"), {"path": f.get("path")}, f"{pre}.memory_files[{fi}]"


# ---------------------------------------------------------------- main
def find_fills():
    """Messages that are empty (no blocks, text, or files) in a newer export but have content in an
    older one. Returns {(conversation, message): (export, lake path, conv index, msg index, message)}
    holding the newest non-empty copy."""
    empty, fills, seen = set(), {}, set()
    for export, copies in exports():
        for c in copies:
            conv_names = [n for n in c.names if category(n) == "conversations"]
            for cname in conv_names:
                raw = c.read(cname); h = sha(raw)
                if h in seen:
                    continue
                seen.add(h)
                for ci, conv in enumerate(json.loads(raw)):
                    for mi, m in enumerate(conv.get("chat_messages") or []):
                        k = (conv["uuid"], m["uuid"])
                        if is_empty(m):
                            empty.add(k)
                        elif k in empty and k not in fills:
                            fills[k] = (export, c.path(cname), ci, mi, m)
    return fills


def sha(b):
    return hashlib.sha256(b).hexdigest()


def msg_digest(conv):
    """Per message: (whole message, words people or the model wrote, tool results)."""
    h = lambda o: sha(json.dumps(o, sort_keys=True, ensure_ascii=False).encode())
    out = {}
    for m in conv.get("chat_messages") or []:
        bl = m.get("content") or []
        words = [m.get("text"), m.get("attachments"), m.get("files"),
                 [(b.get("type"), b.get("text"), b.get("thinking"), b.get("input"), b.get("prompt")) for b in bl if b.get("type") != "tool_result"]]
        out[m["uuid"]] = (h([m.get("text"), bl, m.get("attachments"), m.get("files")]), h(words),
                          h([b.get("content") for b in bl if b.get("type") == "tool_result"]))
    return out


def main():
    w = SafeWriter("claudeAi", name=NAME)
    wd = SafeWriter("claudeDesign", name=NAME)
    fills = find_fills()
    stats = dict(changed=collections.Counter(), filled=collections.Counter(), blocks=collections.Counter(), designBlocks=collections.Counter(), unknown=collections.Counter(),
                 events=0, designEvents=0)
    report = {"exports": [], "conversations": {}, "designChats": {}, "projects": {}, "memories": {}, "skipped": []}
    conv_seen, design_seen, proj_seen = {}, {}, {}   # uuid -> (export, msg digests or None)
    memories = collections.OrderedDict()             # (account, key, sha) -> dict
    misc = collections.defaultdict(list)             # reflections / artifacts per account, newest first
    reflect_seen, artifact_seen = set(), set()
    user_counts = collections.Counter()

    for export, copies in exports():
        account = None
        acct_uuid = None
        for c in copies:
            if "users.json" in c.names:
                users = json.loads(c.read("users.json"))
                if isinstance(users, list) and users:
                    account = users[0].get("email_address")
                    acct_uuid = users[0].get("uuid")
                    break
        if account is None:
            for c in copies:
                if "conversations.json" in c.names:
                    try:
                        convs_peek = json.loads(c.read("conversations.json"))
                        for cv in convs_peek[:5]:
                            aobj = cv.get("account") if isinstance(cv, dict) else None
                            if isinstance(aobj, dict) and aobj.get("uuid"):
                                acct_uuid = aobj["uuid"]
                                account = acct_uuid
                                break
                    except ValueError:
                        pass
                if account:
                    break
        if account is None:
            account = export.split(":")[-1]
        er = {"export": export, "account": account, "copies": [c.label for c in copies], "members": {}, "identicalCopies": 0,
              "differingCopies": []}
        seen_sha = {}                                 # member name -> {sha: first copy path}
        for c in copies:
            for name in c.names:
                cat = category(name)
                if cat is None:
                    if not name.endswith((".DS_Store",)):
                        report["skipped"].append(c.path(name))
                    continue
                raw = c.read(name)
                h = sha(raw)
                prev = seen_sha.setdefault(name, {})
                if h in prev:
                    er["identicalCopies"] += 1
                    continue
                if prev:
                    er["differingCopies"].append({"member": name, "path": c.path(name), "differsFrom": list(prev.values())})
                prev[h] = c.path(name)
                er["members"][cat] = er["members"].get(cat, 0) + 1
                pth = c.path(name)
                try:
                    obj = json.loads(raw)
                except ValueError as e:
                    report.setdefault("unparsed", []).append({"path": pth, "error": str(e)[:200]})
                    print("could not parse", pth, str(e)[:120])
                    continue
                del raw
                if cat == "conversations":
                    tmin = min((m.get("created_at") for cv in obj for m in cv.get("chat_messages") or [] if m.get("created_at")), default=None)
                    tmax = max((m.get("created_at") for cv in obj for m in cv.get("chat_messages") or [] if m.get("created_at")), default=None)
                    chosen = 0
                    for ci, conv in enumerate(obj):
                        cid = conv["uuid"]
                        n = len(conv.get("chat_messages") or [])
                        dig = msg_digest(conv)
                        rec = report["conversations"].setdefault(cid, {"account": account, "candidates": [], "chosen": None,
                                                                         "olderOnlyMessages": 0, "changedSharedMessages": 0})
                        rec["candidates"].append({"path": pth, "export": export, "messages": n})
                        if cid not in conv_seen:
                            conv_seen[cid] = dig
                            rec["chosen"] = pth; rec["chosenExport"] = export
                            emit_conversation(w, conv, ci, account, export, pth, stats, fills)
                            user_counts["chatHumanMessages"] += sum(1 for m in conv.get("chat_messages") or [] if m.get("sender") == "human")
                            chosen += 1
                        else:
                            win = conv_seen[cid]
                            missing = sum(1 for k in dig if k not in win)
                            changed = sum(1 for k, v in dig.items() if k in win and win[k] != v)
                            if export == rec["chosenExport"]:      # a non-identical copy of the same export
                                rec["sameExportCopyMissing"] = rec.get("sameExportCopyMissing", 0) + missing
                                rec["sameExportCopyChanged"] = rec.get("sameExportCopyChanged", 0) + changed
                            else:
                                rec["olderOnlyMessages"] += missing
                                rec["changedSharedMessages"] += changed
                                for k, v in dig.items():
                                    if k in win and win[k][0] != v[0]:
                                        why = ("wordsDiffer" if win[k][1] != v[1] else "toolResultsDiffer" if win[k][2] != v[2]
                                               else "metadataOnly")
                                        stats["changed"][(export, why)] += 1
                    er.setdefault("conversations", []).append({"path": pth, "count": len(obj), "chosen": chosen,
                                                               "messageDateRange": [tmin, tmax]})
                elif cat == "design":
                    did = obj["uuid"]
                    rec = report["designChats"].setdefault(did, {"account": account, "candidates": [], "chosen": None})
                    rec["candidates"].append({"path": pth, "export": export, "messages": len(obj.get("messages") or [])})
                    if did not in design_seen:
                        design_seen[did] = export; rec["chosen"] = pth
                        emit_design(wd, obj, account, export, pth, stats)
                        user_counts["designUserMessages"] += sum(1 for m in obj.get("messages") or [] if m.get("role") == "user")
                        user_counts["designInterjections"] += sum(1 for m in obj.get("messages") or [] for b in
                                                                  ((m.get("content") or {}).get("contentBlocks") or []) if b.get("type") == "user_interjection")
                elif cat == "projects":
                    plist = obj if isinstance(obj, list) else [obj]
                    for pi, p in enumerate(plist):
                        loc = f"[{pi}]" if isinstance(obj, list) else "$"
                        rec = report["projects"].setdefault(p["uuid"], {"account": account, "candidates": [], "chosen": None,
                                                                          "olderOnlyDocs": 0})
                        rec["candidates"].append({"path": pth, "locator": loc, "export": export, "docs": len(p.get("docs") or [])})
                        if p["uuid"] not in proj_seen:
                            proj_seen[p["uuid"]] = {d.get("uuid") for d in p.get("docs") or []}
                            rec["chosen"] = pth
                            user_counts["projectUserRecords"] += emit_project(w, p, account, export, pth, loc)
                        else:
                            rec["olderOnlyDocs"] += sum(1 for d in p.get("docs") or [] if d.get("uuid") not in proj_seen[p["uuid"]])
                elif cat == "memories":
                    for key, txt, ts, extra, loc in memory_items(obj, export, pth):
                        k = (account, key, sha((txt or "").encode()))
                        if k not in memories:
                            memories[k] = dict(key=key, text=txt, ts=ts, extra=extra, path=pth, loc=loc, exports=[export])
                        elif export not in memories[k]["exports"]:
                            memories[k]["exports"].append(export)
                elif cat == "reflections":
                    misc[account].append(("reflections", export, pth, obj))
                elif cat == "artifacts":
                    misc[account].append(("artifacts", export, pth, obj, name.split("/")[1]))
                elif cat == "other":
                    report["skipped"].append(pth)
        report["exports"].append(er)

    # memories, reflections, feedback: one "memories" session per account
    for account in sorted({k[0] for k in memories} | set(misc)):
        sid = "memories"
        base = dict(account=account, host="export", session_id=sid, session_title="memories and reflections",
                    is_subagent=False, on_main_path=True)
        mems = [v for k, v in memories.items() if k[0] == account]
        w.add(event_id=eid("claudeAi", account, sid, "meta"), seq=0, role="meta", kind="meta", locator="$",
              content_json=js({"memoryEntries": len(mems), "note": "one event per distinct memory text; exports lists every export holding it"}),
              lake_path=mems[0]["path"] if mems else None, **base)
        seq = 0
        for v in mems:
            seq += 1
            report["memories"].setdefault(v["key"], []).append({"exports": v["exports"], "path": v["path"]})
            w.add(event_id=eid("claudeAi", account, sid, v["key"], sha((v["text"] or "").encode())[:16]), seq=seq,
                  role="system", kind="context_injection", native_id=v["key"], text=v["text"], ts_utc=to_ts(v["ts"]),
                  source_flags=js({"memoryKey": v["key"], "exports": v["exports"], **v["extra"]}),
                  lake_path=v["path"], locator=v["loc"], **base)
        for item in misc.get(account, []):
            if item[0] == "reflections":
                _, export, pth, obj = item
                for ri, r in enumerate(obj.get("reflections") or []):
                    key = ("reflection", r.get("period"), r.get("created_at"))
                    if key in reflect_seen:
                        continue
                    reflect_seen.add(key); seq += 1
                    w.add(event_id=eid("claudeAi", account, sid, "reflection", r.get("period"), r.get("created_at")), seq=seq,
                          role="system", kind="context_injection", native_id=f"reflection:{r.get('period')}",
                          text=js(r.get("content")), ts_utc=to_ts(r.get("created_at")), content_json=js(r),
                          source_flags=js({"reflection": True, "period": r.get("period"), "export": export}),
                          lake_path=pth, locator=f"$.reflections[{ri}]", **base)
                for fi, f in enumerate(obj.get("feedback") or []):   # empty in every export so far
                    fid = (f or {}).get("uuid") or (f or {}).get("id") or fi
                    conv = (f or {}).get("conversation_uuid") or (f or {}).get("conversation_id")
                    fs = conv or "feedback"
                    w.add(event_id=eid("claudeAi", fs, "feedback", fid), seq=10_000 + fi, role="user", kind="feedback",
                          native_id=str(fid), text=(f or {}).get("comment") or (f or {}).get("text") or (f or {}).get("reason"),
                          ts_utc=to_ts((f or {}).get("created_at")), content_json=js(f), source_flags=js({"export": export}),
                          lake_path=pth, locator=f"$.feedback[{fi}]",
                          **{**base, "session_id": fs, "session_title": None})
                    user_counts["feedback"] += 1
            else:
                _, export, pth, obj, art = item
                if art in artifact_seen:
                    continue
                artifact_seen.add(art)
                asid = f"artifact:{art}"
                abase = dict(base, session_id=asid, session_title=None)
                docs = obj.get("documents") or []
                w.add(event_id=eid("claudeAi", asid, "meta"), seq=0, role="meta", kind="meta", locator="$", lake_path=pth,
                      content_json=js({"artifact": art, "export": export, "documents": len(docs),
                                       "note": "rows a published artifact page stored in its database"}), **abase)
                for di, d in enumerate(docs):
                    w.add(event_id=eid("claudeAi", asid, d.get("collection"), d.get("id"), di), seq=di + 1, role="meta", kind="meta",
                          native_id=d.get("id"), text=js(d.get("data")), ts_utc=to_ts(d.get("updated_at") or d.get("created_at")),
                          content_json=js({k: v for k, v in d.items() if k != "data"}),
                          source_flags=js({"artifactData": True, "collection": d.get("collection")}),
                          lake_path=pth, locator=f"$.documents[{di}]", **abase)

    total, dtotal = w.close(), wd.close()
    convs = report["conversations"]
    newest = {}
    for e in report["exports"]:
        newest[e["account"]] = max(newest.get(e["account"], ""), e["export"])
    report["summary"] = {
        "conversationsEmitted": sum(1 for v in convs.values() if v["chosen"]),
        "chosenFromExport": dict(collections.Counter(f'{v["account"]} {v["chosenExport"]}' for v in convs.values())),
        "conversationsOnlyInOlderExport": sum(1 for v in convs.values() if v["chosenExport"] != newest[v["account"]]),
        "sameExportCopyChanged": sum(v.get("sameExportCopyChanged", 0) for v in convs.values()),
        "sameExportCopyMissing": sum(v.get("sameExportCopyMissing", 0) for v in convs.values()),
        "olderOnlyMessages": sum(v["olderOnlyMessages"] for v in convs.values()),
        "emptyInNewestFilledFromOlder": {f"{k[0]} {k[1]}": v for k, v in sorted(stats["filled"].items())},
        "conversationsWithOlderOnlyMessages": sum(1 for v in convs.values() if v["olderOnlyMessages"]),
        "changedSharedMessages": sum(v["changedSharedMessages"] for v in convs.values()),
        "conversationsWithChangedSharedMessages": sum(1 for v in convs.values() if v["changedSharedMessages"]),
        "changedSharedMessagesByOlderExport": {f"{k[0]} {k[1]}": v for k, v in sorted(stats["changed"].items())},
        "designChatsEmitted": len(design_seen), "projectsEmitted": len(proj_seen),
        "olderOnlyProjectDocs": sum(v["olderOnlyDocs"] for v in report["projects"].values()),
        "memoryEntries": len(memories),
        "blockTypes": {f"{k[0]}:{k[1]}": v for k, v in sorted(stats["blocks"].items())},
        "designBlockTypes": {f"{k[0]}:{k[1]}": v for k, v in sorted(stats["designBlocks"].items())},
        "unknownTypes": {f"{k[0]}:{k[1]}": v for k, v in stats["unknown"].items()},
        "userRecordCounts": dict(user_counts),
        "events": {"claudeAi": total, "claudeDesign": dtotal},
        "loneSurrogatesReplaced": SafeWriter.fixed,
    }
    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    with open(REPORT, "w") as f:
        json.dump(report, f, indent=1, ensure_ascii=False)
    print(json.dumps(report["summary"], indent=1))
    for e in report["exports"]:
        print(e["export"], e["account"], "identical copies skipped:", e["identicalCopies"], "differing:", len(e["differingCopies"]),
              e.get("conversations"))
    return total + dtotal


# ---------------------------------------------------------------- contract checks
def check():
    import duckdb
    rep = json.load(open(REPORT))
    con = duckdb.connect()
    con.execute("SET TimeZone='UTC'")
    for prod in ("claudeAi", "claudeDesign"):
        con.execute(f"create view {prod} as select * from read_parquet('{EVENTS_DIR}/product={prod}/{NAME}-*.parquet')")
    q = lambda s: con.execute(s).fetchall()
    for prod in ("claudeAi", "claudeDesign"):
        print(f"== {prod}")
        print(" sessions by account:", q(f"select account, count(distinct session_id), count(*) from {prod} group by 1"))
        print(" sessions by type:", q(f"""select case when session_id like '%:%' then split_part(session_id, ':', 1)
                                            when session_id = 'memories' then 'memories' else 'chat' end t,
                                       count(distinct session_id), count(*) from {prod} group by 1 order by 1"""))
        print(" first/last ts:", q(f"select account, min(ts_utc)::varchar, max(ts_utc)::varchar from {prod} group by 1"))
        print(" duplicate event_id:", q(f"select count(*) - count(distinct event_id) from {prod}")[0][0])
        for r in q(f"select role, kind, count(*) from {prod} group by 1, 2 order by 1, 2"):
            print("  ", r)
    # independent count of user-role records in the winning raw files
    chosen = collections.defaultdict(set)
    for cid, v in rep["conversations"].items():
        if v["chosen"]:
            chosen[v["chosen"]].add(cid)
    raw_human = raw_tr_only = 0
    texts = {}
    for path, ids in chosen.items():
        data = json.loads(read_lake(path))
        for conv in data:
            if conv["uuid"] in ids:
                for m in conv["chat_messages"]:
                    if m["sender"] == "human":
                        raw_human += 1
                        texts[(conv["uuid"], m["uuid"])] = m["text"]
    ev_user_msgs = q("select count(distinct (session_id, native_id)) from claudeAi where role='user' and session_id not like '%:%' and session_id <> 'memories'")[0][0]
    ev_user_message_events = q("select count(*) from claudeAi where role='user' and kind='message' and session_id not like '%:%'")[0][0]
    print(f"raw human messages in winning copies: {raw_human}; human messages with >=1 user event: {ev_user_msgs}; "
          f"user message events: {ev_user_message_events}")
    raw_design = 0
    for did, v in rep["designChats"].items():
        d = json.loads(read_lake(v["chosen"]))
        raw_design += sum(1 for m in d["messages"] if m.get("role") == "user")
        raw_design += sum(1 for m in d["messages"] for b in (m["content"].get("contentBlocks") or []) if b.get("type") == "user_interjection")
    print(f"design: raw user messages + interjections {raw_design}; user events "
          f"{q('select count(*) from claudeDesign where role=' + chr(39) + 'user' + chr(39))[0][0]}")
    print("events off the main path:", q("select count(*), count(distinct session_id) from claudeAi where not on_main_path"))
    print("message ids found in more than one chat session:",
          q("select count(*) from (select native_id from claudeAi where kind <> 'meta' and session_id not like '%:%' "
            "and session_id <> 'memories' group by 1 having count(distinct session_id) > 1)")[0][0])
    # filled messages: compare with the older copy they came from
    filled = q("select session_id, native_id, text, lake_path, locator from claudeAi where role='user' and kind='message' "
               "and json_extract_string(source_flags, '$.filledFromExport') is not null")
    cache, ok = {}, 0
    for sid, nid, text, path, loc in filled:
        if path not in cache:
            cache[path] = json.loads(read_lake(path))
        ci, mi = (int(x) for x in re.findall(r"\[(\d+)\]", loc)[:2])
        m = cache[path][ci]["chat_messages"][mi]
        ok += m["uuid"] == nid and m["text"] == (text or "")
    print(f"filled human messages: {len(filled)}, byte-equal to their older copy: {ok}")
    # byte-for-byte rebuild for 3 random chat sessions (one of them with filled messages)
    random.seed(7)
    fill_sess = sorted({r[0] for r in filled})
    sess = random.sample(sorted({k[0] for k in texts} - set(fill_sess)), 2) + random.sample(fill_sess, 1 if fill_sess else 0)
    for s in sess:
        rows = q(f"select native_id, text, json_extract_string(source_flags, '$.filledFromExport') from claudeAi "
                 f"where session_id='{s}' and role='user' and kind='message' order by seq")
        got = {nid: t for nid, t, f in rows if not f}
        want = {mid: t for (cid, mid), t in texts.items() if cid == s}
        same = all((got.get(mid) or "") == t for mid, t in want.items() if mid in got)
        missing = [mid for mid, t in want.items() if mid not in got and t]
        print(f"session {s[:8]}: {len(want)} raw human msgs, {len(rows)} rebuilt ({len(rows) - len(got)} filled, checked above), "
              f"byte-equal={same}, raw texts missing={len(missing)}")


def read_lake(p):
    lake = os.path.join(ROOT, "lake")
    if "!" in p:
        arc, member = p.split("!", 1)
        arc = os.path.join(lake, arc)
        if arc.endswith(".zip"):
            with zipfile.ZipFile(arc) as z:
                return z.read(member)
        with tarfile.open(arc) as t:
            return t.extractfile(member).read()
    with open(os.path.join(lake, p), "rb") as f:
        return f.read()


if __name__ == "__main__":
    check() if "--check" in sys.argv else main()
