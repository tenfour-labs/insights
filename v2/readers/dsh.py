"""DSH session logs (the custom agent harness "DeepSeek Harness", app folder DSH-OxAlpha-Performance)
-> events (product `dsh`).

Raw shape
- `macLive/dshSessions/<project folder>/<session id>/session.jsonl.zstd`: one Zstandard-compressed JSONL
  file per session. Line 1 is the session head `{type:"session", id, createdAt, cwd, parentSession,
  origin, delegationDepth, agentPreset, seedLength}`. Every later line is `{type, seq, time, data}`
  (`seq0`/`time0` on packed stream records). `time` is Unix milliseconds.
- Messages: `user/message` (`data` = one message: `content` blocks, `role`, `id`, and `source`, which
  says who put the message into the session: `{kind:"user"}`, a plugin, a subagent report, a
  coordinator relay, a skill invocation, ...), `assistant/message` (`data.message` with `reasoning`,
  `tool-call`, and `text` blocks; `source` names provider and model), `tool/result` (`data.message`
  with `role:"user"` and one `tool-result` block).
- Everything else is harness state: stream chunks (`assistant/chunk`, `text-chunks`,
  `reasoning-chunks`, `tool-call-chunks`), `tool/call` (the harness starting a call the assistant
  message already holds), turn and step markers, queue operations (`agent/inbox/spliced`), request
  headers (system prompt and tool list), titles, goals, compaction, retries.
- `macLive/dshSessionIndex.sqlite` is the app's search index (`persisted_sessions`, `persisted_docs`).
  It holds no title and no model name, and it lists 63 of the 87 sessions, none that lack a file.
  Titles come from the `session/title` records (fallback: `dshStorages/session_projcache.json`);
  models come from the assistant messages.
- `macLive/dshAttachments/v1/objects/<2 hex>/<sha256>`: image files that messages point at by hash.

Decisions a reader of the table should know
- One event per raw record, in file order, except `assistant/message`, `user/message` and
  `tool/result`, which follow rule 4 (one event per block kind; the text blocks of a user message
  join with one newline; images go to `attachments`).
- `kind` for `user/message` comes only from `data.source`: `source.kind == "user"` -> message;
  `source.plugin == "compact"` -> compaction_summary; any other source -> context_injection.
  `source` is copied to `source_flags.source` (scalar values; the full object stays in `content_json`).
  A subagent session's first prompt also has `source.kind == "user"`; `is_subagent` marks those sessions.
- Tool calls: the `tool-call` blocks of `assistant/message` are the `tool_call` events. The matching
  `tool/call` record is kept as `kind="meta"`, so a call is counted once. `tool/code-dispatch-start`
  and `tool/code-dispatch` (calls made by code the model ran) have no role in the source and get
  assistant/tool_call and tool/tool_result, as the Codex reader does for records without a role.
- `request/header` -> system/system_prompt (`text` = the system prompt; `content_json` keeps the
  config and tool list without repeating the prompt). `goal/change` -> meta/context_injection with
  the objective as text. `turn/end` with reason `interrupted` -> meta/interrupt.
- Stream chunk records are kept as meta events with their data in `content_json` and no `text`.
- Copies (rule 9): besides the live app folder, the 2026-08-19 backup
  `raw/20261110/augustStaging/corpusStaging/x10/AgentOps-2026-08-19/dsh-home.tar.zst` holds
  `.dsh/sessions/<project folder>/<session id>/session.jsonl.zstd` from the harness's earlier data
  folder. Those members are read straight from the archive stream (nothing is unpacked into the
  lake) and merged by session id: the copy with the most records wins, a live file before an
  archive member on a tie. For an archive member, `lake_path` is the archive and `locator` is
  `<member>:line:N`. The choice list is in `warehouse/reports/dshCopies.json`.
- Replays (rule 10): a forked session starts with a copy of its parent's records (`seedLength`), and
  a subagent can start from a copy of its parent's context. A message with the same id and text, or
  any other record whose line is byte-identical, gets `replayed: true` in every session except the
  earliest-created one.
- `native_id` is the message id when the record has one, else `seq:<n>` (the harness's own record number).
- `on_main_path` is left empty: the log is linear and has no branch marker.
"""
import collections, glob, hashlib, io, json, os, re, sqlite3, tarfile

import zstandard

from common import ROOT, EventWriter, eid, js, lake_rel, to_ts

PRODUCT = "dsh"
SNAP = os.path.join(ROOT, "lake/raw/20261110c/macLive")
SESSIONS = os.path.join(SNAP, "dshSessions")
INDEX_DB = os.path.join(SNAP, "dshSessionIndex.sqlite")
PROJCACHE = os.path.join(SNAP, "dshStorages/session_projcache.json")
OBJECTS = os.path.join(SNAP, "dshAttachments/v1/objects")
TAR = os.path.join(ROOT, "lake/raw/20261110/augustStaging/corpusStaging/x10/AgentOps-2026-08-19/dsh-home.tar.zst")
TAR_MEMBER = re.compile(r"(?:^|/)\.dsh/sessions/[^/]+/([^/]+)/session\.jsonl\.zstd$")
REPORTS = os.path.join(ROOT, "warehouse/reports")

CHUNK_TYPES = {"assistant/chunk", "text-chunks", "reasoning-chunks", "tool-call-chunks"}
STATE_TYPES = {
    "session/end-seed", "sandbox/mode", "approval/policy", "permission/preset", "subagent/descriptor", "turn/start",
    "turn/end", "step/start", "step/end", "llm/retry", "llm/retry-started", "compaction/start", "compaction/end",
    "compaction/summary", "agent-preset/selected", "todo/write", "request/context", "session/title",
    "session/title-llm-request", "command/run", "command/done", "agent/inbox/spliced", "tool/call",
}
KNOWN_TYPES = CHUNK_TYPES | STATE_TYPES | {
    "session", "user/message", "assistant/message", "tool/result", "tool/code-dispatch-start", "tool/code-dispatch",
    "request/header", "goal/change",
}


def tar_members(path, pattern):
    """{member name: bytes} of the regular members whose name matches. The archive is streamed, not unpacked."""
    out = {}
    with open(path, "rb") as fh, zstandard.ZstdDecompressor().stream_reader(fh) as stream:
        with tarfile.open(fileobj=stream, mode="r|") as tf:
            for m in tf:
                if m.isfile() and pattern.search(m.name):
                    out[m.name] = tf.extractfile(m).read()
    return out


def read_lines(unit):
    """Non-blank lines of one session file. `unit`: {path, member, blob}; blob is set for an archive member."""
    with (io.BytesIO(unit["blob"]) if unit.get("blob") is not None else open(unit["path"], "rb")) as fh:
        data = zstandard.ZstdDecompressor().stream_reader(fh).read()
    for n, raw in enumerate(data.split(b"\n"), 1):
        if raw.strip():
            yield n, raw


def winners():
    """-> ([winning unit per session id], copies report). Session id = the folder that holds the file."""
    cands = collections.defaultdict(list)
    for path in sorted(glob.glob(os.path.join(SESSIONS, "*", "*", "session.jsonl.zstd"))):
        cands[os.path.basename(os.path.dirname(path))].append(dict(path=path, member=None, blob=None))
    if os.path.exists(TAR):
        for name, blob in sorted(tar_members(TAR, TAR_MEMBER).items()):
            cands[TAR_MEMBER.search(name).group(1)].append(dict(path=TAR, member=name, blob=blob))
    units, copies = [], {}
    for sid, cs in sorted(cands.items()):
        for c in cs:
            c["hashes"] = [hashlib.md5(raw).digest() for _, raw in read_lines(c)] if len(cs) > 1 else None
            c["records"] = len(c["hashes"]) if c["hashes"] is not None else sum(1 for _ in read_lines(c))
        cs.sort(key=lambda c: (-c["records"], c["member"] is not None, c["path"]))
        top = cs[0]["hashes"]
        copies[sid] = {"chosen": lake_rel(cs[0]["path"]), "candidates": [
            {"path": lake_rel(c["path"]), **({"member": c["member"]} if c["member"] else {}), "records": c["records"],
             "relation": "chosen" if c is cs[0] else "identical" if c["hashes"] == top else
             "prefix" if top[:len(c["hashes"])] == c["hashes"] else "notPrefix"} for c in cs]}
        units.append(dict(cs[0], sid=sid, copies=len(cs)))
    return units, copies


def scalars(d):
    """Scalar values of a dict, for source_flags. Nested values are named under `omitted`."""
    out, omitted = {}, []
    for k, v in (d or {}).items():
        if isinstance(v, (dict, list)) or (isinstance(v, str) and len(v) > 400):
            omitted.append(k)
        elif v is not None:
            out[k] = v
    if omitted:
        out["omitted"] = sorted(omitted)
    return out


def text_of(blocks):
    parts = [b["text"] for b in blocks or [] if isinstance(b, dict) and b.get("type") == "text"
             and isinstance(b.get("text"), str)]
    return "\n".join(parts) if parts else None


def images_of(blocks):
    out = []
    for b in blocks or []:
        if isinstance(b, dict) and b.get("type") == "image":
            a = dict(b.get("attachment") or {})
            digest = str(a.get("attachmentId") or "").removeprefix("sha256:")
            path = os.path.join(OBJECTS, digest[:2], digest)
            out.append({"type": "image", **a, **({"lakePath": lake_rel(path)} if digest and os.path.exists(path) else {})})
    return out


def record_rows(rec, tools, stats):
    """Rows for one record (not the session head). Each row: role, kind, and optional text,
    content_json, attachments, flags, model, native_id, blk."""
    t, d = rec.get("type"), rec.get("data")
    d = d if isinstance(d, dict) else {}
    seq = rec.get("seq", rec.get("seq0"))
    flags = {"type": t, "seq": seq}
    base = dict(ts=rec.get("time", rec.get("time0")), native_id=f"seq:{seq}")
    row = lambda role, kind, **kw: dict(base, role=role, kind=kind, flags=dict(
        flags, **{k: v for k, v in kw.pop("f", {}).items() if v is not None}), **kw)
    if t not in KNOWN_TYPES or t == "session":         # a second head record is kept whole, like an unknown type
        stats["unknownTypes"][str(t)] += 1
        return [row("meta", "meta", content_json=rec)]
    if t in CHUNK_TYPES:
        return [row("meta", "meta", content_json=d)]
    if t == "user/message":
        src = d.get("source") if isinstance(d.get("source"), dict) else {}
        blocks = d.get("content") if isinstance(d.get("content"), list) else []
        kind = ("message" if src.get("kind") == "user" else
                "compaction_summary" if src.get("plugin") == "compact" else "context_injection")
        f = {"source": scalars(src)}
        if rec.get("surfaceOp") is not None:
            f["surfaceOp"] = rec["surfaceOp"]
        if rec.get("sourceEventSeqs"):
            f["sourceEventSeqs"] = len(rec["sourceEventSeqs"])
        plain = (len(blocks) == 1 and isinstance(blocks[0], dict) and set(blocks[0]) == {"type", "text"}
                 and "omitted" not in f["source"])
        stats["userSources"][src.get("kind") or "noKind:" + ",".join(sorted(src)[:3])] += 1
        return [row(d.get("role") or "user", kind, text=text_of(blocks), content_json=None if plain else d,
                    attachments=images_of(blocks), native_id=d.get("id"), f=f)]
    if t == "assistant/message":
        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
        src = msg.get("source") if isinstance(msg.get("source"), dict) else {}
        response = (src.get("replayState") or {}).get("response") or {}
        f = {k: v for k, v in (("turn", d.get("turn")), ("step", d.get("step")), ("sourceKind", src.get("kind")),
                               ("provider", src.get("provider")), ("stopReason", response.get("stopReason")),
                               ("interrupted", d.get("interrupted"))) if v is not None}
        common = dict(model=src.get("model"), native_id=msg.get("id"))
        role = msg.get("role") or "assistant"
        blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
        if not blocks:
            return [row(role, "meta", content_json={k: v for k, v in d.items() if k != "message"} | {
                "message": {k: v for k, v in msg.items() if k != "source"}}, f=f, **common)]
        out = []
        for i, b in enumerate(blocks):
            bt = b.get("type") if isinstance(b, dict) else None
            extra = isinstance(b, dict) and set(b) - {"type", "text"}
            if bt == "reasoning":
                out.append(row(role, "thinking", text=b.get("text"), content_json=b if extra else None, blk=i, f=f,
                               **common))
            elif bt == "text":
                out.append(row(role, "message", text=b.get("text"), content_json=b if extra else None, blk=i, f=f,
                               **common))
            elif bt == "tool-call":
                tools[b.get("id")] = b.get("name")
                args = b.get("arguments")
                args = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
                out.append(row(role, "tool_call", text=f"{b.get('name')}\n{args}", content_json=b, blk=i,
                               f=dict(f, tool=b.get("name"), tool_use_id=b.get("id")), **common))
            else:
                stats["unknownBlocks"][f"assistant:{bt}"] += 1
                out.append(row(role, "meta", content_json=b, blk=i, f=f, **common))
        return out
    if t == "tool/result":
        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
        blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
        out = []
        for i, b in enumerate(blocks):
            if not isinstance(b, dict) or b.get("type") != "tool-result":
                stats["unknownBlocks"][f"toolResult:{b.get('type') if isinstance(b, dict) else type(b).__name__}"] += 1
                out.append(row(msg.get("role") or "user", "meta", content_json=b, blk=i, native_id=msg.get("id")))
                continue
            parts = b.get("content") if isinstance(b.get("content"), list) else []
            call = b.get("toolCallId")
            f = {"turn": d.get("turn"), "step": d.get("step"), "sourceKind": (msg.get("source") or {}).get("kind"),
                 "tool_use_id": call}
            if tools.get(call):
                f["tool"] = tools[call]
            if b.get("isError"):
                f["is_error"] = True
            cj = {}
            if len(parts) != 1 or not (isinstance(parts[0], dict) and set(parts[0]) == {"type", "text"}):
                cj["content"] = b.get("content")
            if not out:                              # the structured result belongs to the first block
                if d.get("meta") is not None:
                    cj["meta"] = d["meta"]
                if d.get("error") is not None:
                    cj["error"] = d["error"]
                    f["errorCode"] = d["error"].get("code") if isinstance(d["error"], dict) else None
            out.append(row(msg.get("role") or "user", "tool_result", text=text_of(parts), content_json=cj or None,
                           attachments=images_of(parts), blk=i, native_id=msg.get("id"), f=f))
        return out or [row(msg.get("role") or "user", "meta", content_json=d, native_id=msg.get("id"))]
    if t == "tool/code-dispatch-start":
        return [row("assistant", "tool_call", text=f"{d.get('name')}\n{json.dumps(d.get('arguments'), ensure_ascii=False)}",
                    content_json=d, f={"tool": d.get("name"), "tool_use_id": d.get("subCallId"),
                                       "rootCallId": d.get("rootCallId")})]
    if t == "tool/code-dispatch":
        f = {"tool": d.get("name"), "tool_use_id": d.get("subCallId"), "rootCallId": d.get("rootCallId")}
        if d.get("isError"):
            f["is_error"] = True
        return [row("tool", "tool_result", text=text_of(d.get("content")), content_json=d,
                    attachments=images_of(d.get("content")), f=f)]
    if t == "request/header":
        header = d.get("header") if isinstance(d.get("header"), dict) else {}
        system = header.get("system")
        cj = dict(d, header=dict(header, system=None, systemIsEventText=True)) if isinstance(system, str) else d
        config = header.get("config") or {}
        return [row("system", "system_prompt", text=system if isinstance(system, str) else None, content_json=cj,
                    model=config.get("model"), f={"reason": d.get("reason") if not isinstance(d.get("reason"), (dict, list))
                                                  else None, "provider": config.get("provider")})]
    if t == "goal/change":
        goal = d.get("goal") if isinstance(d.get("goal"), dict) else {}
        return [row("meta", "context_injection", text=goal.get("objective"), content_json=d,
                    f={"operation": d.get("operation"), "phase": goal.get("phase"), "goalId": goal.get("id")})]
    # harness state
    f, text, kind, model = {}, None, "meta", None
    if t == "tool/call":
        tools[d.get("callId")] = d.get("name")
        f = {"tool": d.get("name"), "tool_use_id": d.get("callId")}
    elif t == "turn/end":
        reason = d.get("reason") if isinstance(d.get("reason"), dict) else {}
        f = {"reason": reason.get("kind")}
        stats["turnEnds"][str(reason.get("kind"))] += 1
        if reason.get("kind") == "interrupted":
            kind = "interrupt"
    elif t == "session/title":
        text, f = d.get("title"), {"titleSource": (d.get("source") or {}).get("kind")}
    elif t == "compaction/summary":
        text, model = text_of(d.get("summary")), d.get("model")
    elif t == "command/run":
        f = {"command": d.get("name"), "sourceKind": (d.get("source") or {}).get("kind")}
    elif t == "command/done":
        text = d.get("text") if isinstance(d.get("text"), str) else None
    elif t == "agent/inbox/spliced":
        f = {"target": d.get("target"), "outcome": d.get("outcome"),
             "insertedSources": [(m.get("source") or {}).get("kind") for m in d.get("inserted") or []
                                 if isinstance(m, dict)] or None}
    elif t == "request/context":
        model, f = d.get("model"), {"provider": d.get("provider")}
    return [row("meta", kind, text=text, content_json=d or None, model=model, f={k: v for k, v in f.items() if v is not None})]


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


def session_rows(unit, stats):
    """-> (head record, facts, rows). Each row carries its line number and a replay key."""
    path = f"{unit['path']}:{unit['member']}" if unit["member"] else unit["path"]
    head, rows, tools = None, [], {}
    facts = dict(records=0, firstTs=None, lastTs=None, models=collections.Counter(), titles=[], descriptor=None,
                 endSeedLines=[])
    for line, raw in read_lines(unit):
        facts["records"] += 1
        try:
            rec = json.loads(raw)
        except ValueError:
            rec = None
        if not isinstance(rec, dict):                  # keep the line as text so nothing is dropped
            stats["unparsedLines"].append(f"{lake_rel(unit['path'])}:{unit['member'] or ''}:{line}")
            rows.append(dict(role="meta", kind="meta", text=raw.decode("utf-8", "replace"), flags={"parseError": True},
                             line=line, key=hashlib.md5(raw).digest()))
            continue
        t = rec.get("type")
        stats["types"][str(t)] += 1
        if t == "session" and head is None:
            head = dict(rec, line=line)
            continue
        if t == "subagent/descriptor":
            facts["descriptor"] = rec.get("data")
        elif t == "session/title":
            facts["titles"].append({k: v for k, v in (rec.get("data") or {}).items() if k != "messageSeqs"})
        elif t == "session/end-seed":
            facts["endSeedLines"].append(line)
        raw_key = hashlib.md5(raw).digest()
        for r in record_rows(rec, tools, stats):
            r["line"] = line
            if not r.get("native_id") or str(r["native_id"]).startswith("seq:"):
                r["key"] = raw_key                     # no message id: the line itself is the identity
            else:
                body = r.get("text") if r.get("text") is not None else js(r.get("content_json")) or ""
                r["key"] = hashlib.md5(f"{r['native_id']}\x1f{r.get('blk')}\x1f{r['kind']}\x1f".encode()
                                       + hashlib.md5(body.encode("utf-8", "surrogatepass")).digest()).digest()
            ts = to_ts(r.get("ts"))
            r["ts_utc"] = ts
            if ts is not None:
                facts["firstTs"] = ts if facts["firstTs"] is None or ts < facts["firstTs"] else facts["firstTs"]
                facts["lastTs"] = ts if facts["lastTs"] is None or ts > facts["lastTs"] else facts["lastTs"]
            if r.get("model") and r["role"] == "assistant":
                facts["models"][r["model"]] += 1
            rows.append(r)
    return head, facts, rows


def main():
    units, copies = winners()
    stats = dict(types=collections.Counter(), unknownTypes=collections.Counter(), unknownBlocks=collections.Counter(),
                 userSources=collections.Counter(), turnEnds=collections.Counter(), unparsedLines=[], surrogateFixes=0)
    index, docs = {}, collections.Counter()
    if os.path.exists(INDEX_DB):
        con = sqlite3.connect(f"file:{INDEX_DB}?mode=ro&immutable=1", uri=True)
        for sid, revision, generation in con.execute("select id, revision, generation from persisted_sessions"):
            index[sid] = {"revision": revision, "generation": generation}
        docs.update(dict(con.execute("select session_id, count(*) from persisted_docs group by 1")))
        con.close()
    cache = {}
    if os.path.exists(PROJCACHE):
        with open(PROJCACHE, encoding="utf-8") as fh:
            cache = ((json.load(fh).get("tables") or {}).get("sessions")) or {}

    # pass 1: which copy of each record is the first one (rule 10)
    first, created = {}, {}
    for unit in units:
        path = (unit["path"], unit["member"])
        scratch = dict(stats, types=collections.Counter(), unknownTypes=collections.Counter(),
                       unknownBlocks=collections.Counter(), userSources=collections.Counter(),
                       turnEnds=collections.Counter(), unparsedLines=[])
        head, _, rows = session_rows(unit, scratch)
        sid = (head or {}).get("id") or unit["sid"]
        created[path] = (head or {}).get("createdAt") or 0
        for r in rows:
            rank = (created[path], sid, r["line"], r.get("blk") or 0)
            if r["key"] not in first or rank < first[r["key"]]:
                first[r["key"]] = rank

    # pass 2: write
    w = EventWriter(PRODUCT)
    replayed, by_kind, sessions = collections.Counter(), collections.Counter(), 0
    for unit in units:
        path = (unit["path"], unit["member"])
        head, facts, rows = session_rows(unit, stats)
        head = head or {}
        sid = head.get("id") or unit["sid"]
        rel = lake_rel(unit["path"])
        where = f"{unit['member']}:" if unit["member"] else ""      # an archive member is named in the locator
        inner = unit["member"] or unit["path"]
        desc = facts["descriptor"] if isinstance(facts["descriptor"], dict) else {}
        cached = ((cache.get(sid) or {}).get("rows") or {})
        cache_title = (cached.get("title") or {}).get("val")
        title = (facts["titles"][-1].get("title") if facts["titles"] else None) or cache_title or desc.get("label")
        model = facts["models"].most_common(1)[0][0] if facts["models"] else desc.get("agentModel")
        base = dict(client=None, host="mac", session_id=sid, session_title=clean(title, stats),
                    parent_session_id=head.get("parentSession"), is_subagent=head.get("origin") == "subagent",
                    cwd=head.get("cwd"), lake_path=rel)
        info = {
            "session": {k: v for k, v in head.items() if k not in ("type", "line")}, "projectFolder":
            os.path.basename(os.path.dirname(os.path.dirname(inner))), "records": facts["records"],
            "copiesInLake": unit["copies"], "tarMember": unit["member"],
            "firstTs": facts["firstTs"].isoformat() if facts["firstTs"] else None,
            "lastTs": facts["lastTs"].isoformat() if facts["lastTs"] else None, "models": dict(facts["models"]),
            "subagentDescriptor": desc or None, "titles": facts["titles"], "projectionCacheTitle": cache_title,
            "endSeedLines": facts["endSeedLines"], "searchIndex": dict(index[sid], docs=docs.get(sid, 0)) if sid in index
            else None,
        }
        w.add(event_id=eid(PRODUCT, sid, "line:1"), seq=0, role="meta", kind="meta", ts_utc=to_ts(head.get("createdAt")),
              model=model, content_json=clean(js(info), stats), locator=f"{where}line:{head.get('line', 1)}", **base)
        sessions += 1
        for seq, r in enumerate(rows, 1):
            blk = r.get("blk")
            loc = f"line:{r['line']}" + (f"#{blk}" if blk is not None else "")
            flags = r.get("flags") or {}
            if first[r["key"]] != (created[path], sid, r["line"], blk or 0):
                flags = dict(flags, replayed=True)
                replayed[f"{r['role']}/{r['kind']}"] += 1
            by_kind[f"{r['role']}/{r['kind']}"] += 1
            text = r.get("text")
            w.add(event_id=eid(PRODUCT, sid, loc), seq=seq, native_id=r.get("native_id"), ts_utc=r.get("ts_utc"),
                  role=r["role"], kind=r["kind"], model=r.get("model"), text=clean(text if text != "" else None, stats),
                  content_json=clean(js(r.get("content_json")), stats), attachments=clean(js(r.get("attachments")), stats),
                  source_flags=clean(js(flags), stats), locator=where + loc, **base)
    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "dshCopies.json"), "w", encoding="utf-8") as fh:
        json.dump(copies, fh, indent=1)
    summary = {
        "sessions": sessions, "events": total, "eventsByRoleKind": dict(by_kind.most_common()),
        "replayed": dict(replayed.most_common()), "replayedTotal": sum(replayed.values()),
        "recordTypes": dict(stats["types"].most_common()), "unknownRecordTypes": dict(stats["unknownTypes"]),
        "unknownBlocks": dict(stats["unknownBlocks"]), "userMessageSources": dict(stats["userSources"].most_common()),
        "turnEndReasons": dict(stats["turnEnds"]), "unparsedLines": stats["unparsedLines"],
        "surrogateFixes": stats["surrogateFixes"], "sessionsInSearchIndex": sum(1 for s in copies if s in index),
        "sessionsFromArchiveMembers": sum(1 for u in units if u["member"]),
        "copyRelations": dict(collections.Counter(c["relation"] for v in copies.values() for c in v["candidates"])),
        "searchIndexSessionsWithoutFile": sorted(set(index) - set(copies)),
    }
    with open(os.path.join(REPORTS, "dshReaderStats.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1)
    print(json.dumps(summary, indent=1))
    return total


if __name__ == "__main__":
    main()
