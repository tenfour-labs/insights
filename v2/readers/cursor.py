"""Cursor IDE (two installs gathered on fgBackstage: Linux and Windows) -> events.

Raw shape. Each install has one global database (`cursorLinux-9f8f83e5.vscdb` on
Linux, `User/globalStorage/state.vscdb` on Windows) plus one small database per
workspace. All are SQLite with two key-value tables:

- `cursorDiskKV` in the global database holds the chats:
  - `composerData:<composerId>`: one chat ("composer"). `fullConversationHeadersOnly`
    lists its bubbles in display order; `conversationState` is "~" + base64 protobuf
    whose field 1 lists the sha256 ids of the messages the model saw last (system
    prompt, injected context, summaries, tool results). `subagentInfo` marks a
    subagent chat and names its parent.
  - `bubbleId:<composerId>:<bubbleId>`: one bubble. `type` 1 = user, 2 = AI. An AI
    bubble holds text, or `thinking`, or `toolFormerData` (tool call and its result).
  - `agentKv:blob:<sha256>`: content-addressed model messages (JSON with role and
    content blocks) and other blobs.
  - `checkpointId:<composerId>:<id>`: file-state checkpoints taken during a chat.
- `ItemTable` in each workspace database holds `composer.composerData` (headers of
  the chats opened in that workspace) and `aiService.prompts` / `aiService.generations`
  (the prompt box history).

`projects/*/agent-transcripts/*.jsonl` hold a second, shorter copy of some chats
(no tool results, no timestamps). The database copy always has more records, so
those files only feed the copies report.

Events per chat: seq 0 meta; bubbles in header order; bubbles stored for the chat
but missing from the header list (flag `notInHeaders`); header entries whose bubble
is missing (meta); the model-context messages from `conversationState` (flag
`store="agentKv"`); checkpoint records (meta). Each workspace's prompt history is
emitted as its own session (`aiService:<install>:<workspace>`), role `meta`, because
the source gives those records no role.
"""
import base64, glob, hashlib, json, os, re, sqlite3, sys
from collections import Counter, defaultdict

from common import RAW, EventWriter, eid, js, lake_rel, snapshot_of, snapshot_paths, to_ts

PRODUCT = "cursor"
BASE = os.path.join(RAW, "gathered/claudeHistoryReview/fgBackstage")
REPORTS = os.path.join(os.path.expanduser("~"), "data/aiCorpus/warehouse/reports")


def discover_installs():
    out = []
    for gpath in snapshot_paths("fgBackstage/cursorLinux/globalStorage/state.vscdb", newest_first=True):
        snap = snapshot_of(gpath) or "sync"
        cdir = os.path.dirname(os.path.dirname(gpath))
        out.append({
            "name": f"cursorLinux_{snap}",
            "host": "fgBackstage",
            "global": gpath,
            "workspaces": sorted(glob.glob(os.path.join(cdir, "workspaceStorage/*/state.vscdb"))),
            "projects": os.path.join(cdir, "projects"),
        })
    out.extend([
        {"name": "cursorLinux", "host": "fgBackstage",
         "global": os.path.join(BASE, "cursorLinux/cursorLinux-9f8f83e5.vscdb"),
         "workspaces": [p for p in sorted(glob.glob(os.path.join(BASE, "cursorLinux/*.vscdb")))
                        if not p.endswith("9f8f83e5.vscdb")],
         "projects": os.path.join(BASE, "cursorLinux/projects")},
        {"name": "cursorWindows", "host": "windows",
         "global": os.path.join(BASE, "cursorWindows/User/globalStorage/state.vscdb"),
         "workspaces": sorted(glob.glob(os.path.join(BASE, "cursorWindows/User/workspaceStorage/*/state.vscdb"))),
         "projects": os.path.join(BASE, "cursorWindows/projects")},
    ])
    return out


INSTALLS = discover_installs()
# composerData fields that are either represented by events or are local blob keys
COMPOSER_SKIP = {"fullConversationHeadersOnly", "conversationState", "originalFileStates",
                 "blobEncryptionKey", "speculativeSummarizationEncryptionKey", "richText"}
BUBBLE_FLAG_KEYS = ("capabilityType", "unifiedMode", "isAgentic", "isSimulatedMsg", "simulatedMsgReason",
                    "isPlanExecution", "planTitle", "serverBubbleId", "requestId")
CONTEXT_ATTACH_KEYS = ("fileSelections", "folderSelections", "selections", "selectedImages", "terminalSelections",
                       "terminalFiles", "externalLinks", "selectedDocs", "subagentSelections", "cursorRules",
                       "selectedCommits", "selectedPullRequests")


def connect(path):
    return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)


def nonempty(d):
    return {k: v for k, v in d.items() if v not in (None, "", [], {}, False)}


def pb_fields(b):
    """Minimal protobuf wire decoder: list of (field number, wire type, value)."""
    def varint(i):
        r = s = 0
        while True:
            x = b[i]; i += 1; r |= (x & 0x7F) << s; s += 7
            if x < 0x80:
                return r, i
    out, i = [], 0
    while i < len(b):
        key, i = varint(i)
        fn, wt = key >> 3, key & 7
        if wt == 0:
            v, i = varint(i)
        elif wt == 2:
            n, i = varint(i); v = b[i:i + n]; i += n
        elif wt == 1:
            v = b[i:i + 8]; i += 8
        elif wt == 5:
            v = b[i:i + 4]; i += 4
        else:
            raise ValueError(f"wire type {wt}")
        out.append((fn, wt, v))
    return out


def state_refs(cs):
    """conversationState string -> (ordered blob hashes, {field: count}, field-18 strings)."""
    if not cs or not cs.startswith("~") or len(cs) < 2:
        return [], {}, []
    raw = base64.b64decode(cs[1:] + "=" * (-len(cs[1:]) % 4))
    fs = pb_fields(raw)
    counts = Counter(str(fn) for fn, _, _ in fs)
    paths = []
    for fn, wt, v in fs:
        if fn == 18 and wt == 2:
            try:
                paths.append(v.decode())
            except UnicodeDecodeError:
                pass
    return [v.hex() for fn, wt, v in fs if fn == 1 and wt == 2], dict(counts), paths


def slim_block(b):
    """Image blocks carry the picture as hex; keep size and hash, the bytes stay in the lake."""
    if b.get("type") == "image" and isinstance(b.get("image"), dict) and "hex" in b["image"]:
        h = b["image"]["hex"]
        return {"type": "image", "bytes": len(h) // 2, "sha1": hashlib.sha1(h.encode()).hexdigest(),
                "mediaType": b.get("mediaType") or b.get("mimeType")}
    return b


def load_blob(con, h):
    r = con.execute("select value from cursorDiskKV where key=?", ("agentKv:blob:" + h,)).fetchone()
    if r is None:
        return None, "missing"
    v = r[0] if isinstance(r[0], (bytes, bytearray)) else (r[0] or "").encode()
    if v[:1] == b"{":
        try:
            return json.loads(v), "json"
        except ValueError:
            return v, "badjson"
    return v, "binary"


def kv_events(msg):
    """One model-context message -> list of (role, kind, text, content_json, attachments, model, block index)."""
    role = msg.get("role")
    content = msg.get("content")
    model = ((msg.get("providerOptions") or {}).get("cursor") or {}).get("modelName")
    if isinstance(content, str):
        kind = {"system": "system_prompt", "user": "message", "assistant": "message"}.get(role, "meta")
        return [(role, kind, content, None, None, model, 0)]
    if not isinstance(content, list):
        return [(role or "meta", "meta", None, js(msg), None, model, 0)]
    out, texts, atts, first_text = [], [], [], None
    for i, b in enumerate(content):
        t = b.get("type")
        bm = ((b.get("providerOptions") or {}).get("cursor") or {}).get("modelName") or model
        if t == "text":
            if role == "user":                      # rule 4: user text blocks join into one message
                texts.append(b.get("text") or "")
                first_text = i if first_text is None else first_text
            else:
                out.append((role, "message", b.get("text"), None, None, bm, i))
        elif t == "image":
            atts.append(slim_block(b))
        elif t == "reasoning":
            out.append((role, "thinking", b.get("text"), js(b), None, bm, i))
        elif t == "redacted-reasoning":
            out.append((role, "thinking", None, js(b), None, bm, i))
        elif t == "tool-call":
            args = b.get("args")
            out.append((role, "tool_call", f"{b.get('toolName')}\n{json.dumps(args, ensure_ascii=False)}", js(b),
                        None, bm, i))
        elif t == "tool-result":
            res = b.get("result")
            text = res if isinstance(res, str) else json.dumps(res, ensure_ascii=False)
            out.append((role, "tool_result", text, js(b), None, bm, i))
        else:
            out.append((role, "meta", None, js(b), None, bm, i))
    if role == "user":
        out.insert(0, (role, "message", "\n".join(texts) if texts else None,
                       js([slim_block(b) for b in content]) if len(content) > 1 or atts else None,
                       js(atts), model, first_text or 0))
    return out


def bubble_events(b):
    """One bubble -> list of (role, kind, text, content_json, attachments, flags)."""
    btype = b.get("type")
    role = {1: "user", 2: "assistant"}.get(btype, str(btype))
    meta = nonempty({k: v for k, v in b.items()
                     if k not in ("text", "richText", "thinking", "toolFormerData", "conversationState", "_v",
                                  "type", "bubbleId", "createdAt")})
    base_flags = {"bubbleType": btype, **{k: b[k] for k in BUBBLE_FLAG_KEYS if b.get(k) not in (None, "", False)}}
    out = []
    if btype == 1:
        ctx = b.get("context") or {}
        att = []
        for k in CONTEXT_ATTACH_KEYS:
            for item in ctx.get(k) or []:
                att.append({"type": k, "item": item})
        for img in b.get("images") or []:
            att.append({"type": "image", "item": img})
        out.append((role, "message", b.get("text"), js(meta), js(att), base_flags))
        return out
    th = b.get("thinking")
    if th:
        out.append((role, "thinking", th.get("text") if isinstance(th, dict) else th,
                    js(th) if isinstance(th, dict) and set(th) - {"text"} else None, None, dict(base_flags)))
    if b.get("text"):
        out.append((role, "message", b["text"], None, None, dict(base_flags)))
    tf = b.get("toolFormerData")
    if tf:
        flags = dict(base_flags, tool=tf.get("name"), toolStatus=tf.get("status"))
        if tf.get("userDecision") is not None:
            flags["userDecision"] = tf["userDecision"]
        args = tf.get("rawArgs") if tf.get("rawArgs") not in (None, "", "{}") else tf.get("params")
        call = {k: v for k, v in tf.items() if k not in ("result", "toolCallBinary", "error")}
        out.append((role, "tool_call", f"{tf.get('name')}\n{args if args is not None else ''}", js(call), None, flags))
        if tf.get("result") is not None or tf.get("error") is not None:
            res = tf.get("result")
            text = res if res is not None else tf.get("error")
            out.append(("tool", "tool_result", text,
                        js(nonempty({"result": res, "error": tf.get("error"), "status": tf.get("status")})), None,
                        dict(flags)))
    if not out:                                     # empty or status-only bubble: keep the raw record
        out.append((role, "meta", None, js(meta), None, base_flags))
    elif meta:                                      # bubble-level metadata rides on the first event
        r, k, t, cj, a, f = out[0]
        merged = {"bubble": meta}
        if cj:
            merged["block"] = json.loads(cj)
        out[0] = (r, k, t, js(merged), a, f)
    return out


def transcript_user_texts(path):
    out = []
    for line in open(path, encoding="utf-8"):
        d = json.loads(line)
        if d.get("role") != "user":
            continue
        c = (d.get("message") or {}).get("content")
        texts = [b.get("text") or "" for b in c if isinstance(b, dict) and b.get("type") == "text"] \
            if isinstance(c, list) else [c or ""]
        out.append("\n".join(texts))
    return out


def norm_query(t):
    """For the copies check only: the transcript wraps queries in <user_query> and may differ in whitespace."""
    m = re.search(r"<user_query>\n?(.*?)\n?</user_query>", t, re.S)
    return " ".join((m.group(1) if m else t).split())


def same_message(a, b):
    return a == b or (a and b and (a in b or b in a))


def main():
    w = EventWriter(PRODUCT)
    copies, stats = {}, Counter()
    unknown_bubble = Counter()
    raw_user = Counter()
    not_emitted = Counter()
    all_sessions = []

    # ---------- pass 1: read every install's composers and work out replays ----------
    installs = []
    blob_owner = defaultdict(list)          # blob hash -> [(createdAt, composerId)]
    for inst in INSTALLS:
        con = connect(inst["global"])
        comps = {}
        for k, v in con.execute("select key, value from cursorDiskKV where key like 'composerData:%'"):
            cid = k.split(":", 1)[1]
            comps[cid] = json.loads(v) if v else None
        bubble_ids = defaultdict(list)       # values are read per chat in pass 2 to keep memory small
        for (k,) in con.execute("select key from cursorDiskKV where key like 'bubbleId:%'"):
            _, cid, bid = k.split(":", 2)
            bubble_ids[cid].append(bid)
        for k, n in con.execute("select key, 1 from cursorDiskKV"):
            p = k.split(":")[0]
            if p not in ("composerData", "bubbleId", "checkpointId", "agentKv"):
                not_emitted[f"{inst['name']}:cursorDiskKV:{'composer.content' if p.startswith('composer.content') else p}"] += 1
        headers = {}
        hrow = con.execute("select value from ItemTable where key='composer.composerHeaders'").fetchone()
        for h in (json.loads(hrow[0]).get("allComposers") or []) if hrow else []:
            headers[h["composerId"]] = dict(h, _from=lake_rel(inst["global"]) + "#ItemTable.composer.composerHeaders")
        ws_listing = defaultdict(list)       # composerId -> workspace db paths listing it
        for wp in inst["workspaces"]:
            wcon = connect(wp)
            r = wcon.execute("select value from ItemTable where key='composer.composerData'").fetchone()
            for h in (json.loads(r[0]).get("allComposers") or []) if r else []:
                ws_listing[h["composerId"]].append(lake_rel(wp))
                headers.setdefault(h["composerId"], dict(h, _from=lake_rel(wp) + "#ItemTable.composer.composerData"))
            wcon.close()
        refs = {}
        for cid, d in comps.items():
            hashes, counts, paths = state_refs((d or {}).get("conversationState"))
            refs[cid] = (hashes, counts, paths)
            created = (d or {}).get("createdAt") or 0
            for h in set(hashes):
                blob_owner[h].append((created, f"{inst['name']}:{cid}"))
        installs.append(dict(inst, con=con, comps=comps, bubble_ids=bubble_ids,
                             headers=headers, ws_listing=ws_listing, refs=refs))
    first_owner = {h: min(v)[1] for h, v in blob_owner.items()}
    bubble_owner = defaultdict(list)
    for inst in installs:
        for cid, bids in inst["bubble_ids"].items():
            for bid in bids:
                bubble_owner[bid].append(((inst["comps"].get(cid) or {}).get("createdAt") or 0, cid))
    first_bubble_owner = {bid: min(v)[1] for bid, v in bubble_owner.items()}

    # ---------- pass 2: emit ----------
    seen_cids = set()
    for inst in installs:
        con, comps, host = inst["con"], inst["comps"], inst["host"]
        glob_rel = lake_rel(inst["global"])
        transcripts = {os.path.basename(p)[:-6]: p for p in
                       glob.glob(os.path.join(inst["projects"], "*/agent-transcripts/**/*.jsonl"), recursive=True)}
        for cid in sorted(comps, key=lambda c: ((comps[c] or {}).get("createdAt") or 0, c)):
            if cid in seen_cids:
                stats["duplicateComposerSkipped"] += 1
                continue
            seen_cids.add(cid)
            d = comps[cid] or {}
            hdr = inst["headers"].get(cid) or {}
            bs = {k.split(":", 2)[2]: (json.loads(v) if v else None) for k, v in con.execute(
                "select key, value from cursorDiskKV where key >= ? and key < ?", (f"bubbleId:{cid}:", f"bubbleId:{cid};"))}
            hashes, counts, paths = inst["refs"][cid]
            sub = d.get("subagentInfo") or hdr.get("subagentInfo") or {}
            cwd = ((hdr.get("workspaceIdentifier") or {}).get("uri") or {}).get("fsPath")
            ses_model = (d.get("modelConfig") or {}).get("modelName")
            base = dict(client="ide", host=host, session_id=cid, session_title=d.get("name") or hdr.get("name"),
                        parent_session_id=sub.get("parentComposerId"), is_subagent=bool(sub))
            sm = {k: v for k, v in d.items() if k not in COMPOSER_SKIP}
            sm.update({"install": inst["name"], "headerCount": len(d.get("fullConversationHeadersOnly") or []),
                       "originalFileStates": sorted((d.get("originalFileStates") or {}).keys()) or None,
                       "conversationStateFields": counts or None, "conversationStateFiles": paths or None,
                       "workspaceHeader": {k: v for k, v in hdr.items() if k != "_from"} or None,
                       "workspaceDatabases": inst["ws_listing"].get(cid) or None})
            meta_flags = {"composerDataNull": True} if comps[cid] is None else None
            seq = 0
            rows = []

            def add(**r):
                rows.append(r)

            add(event_id=eid(PRODUCT, cid, "meta"), seq=0, role="meta", kind="meta", ts_utc=to_ts(d.get("createdAt")),
                model=ses_model, content_json=js(nonempty(sm)), source_flags=js(meta_flags), on_main_path=True,
                lake_path=glob_rel, locator=f"cursorDiskKV:composerData:{cid}")
            last_model = ses_model

            def emit_bubble(bid, b, extra_flags, on_main):
                nonlocal seq, last_model
                if b is None:
                    seq += 1
                    add(event_id=eid(PRODUCT, cid, bid), seq=seq, native_id=bid, role="meta", kind="meta",
                        source_flags=js(dict(extra_flags, bubbleNull=True)), on_main_path=on_main,
                        lake_path=glob_rel, locator=f"cursorDiskKV:bubbleId:{cid}:{bid}")
                    return
                if b.get("type") not in (1, 2):
                    unknown_bubble[f"type={b.get('type')}"] += 1
                if b.get("type") == 1:
                    raw_user["bubble"] += 1
                    mi = (b.get("modelInfo") or {}).get("modelName")
                    if mi:
                        last_model = mi
                evs = bubble_events(b)
                for bi, (role, kind, text, cj, att, flags) in enumerate(evs):
                    seq += 1
                    flags = dict(flags, **extra_flags)
                    if first_bubble_owner.get(bid, cid) != cid and kind == "message":
                        flags["replayed"] = True
                    add(event_id=eid(PRODUCT, cid, bid if bi == 0 else f"{bid}#{bi}"), seq=seq, native_id=bid,
                        on_main_path=on_main, ts_utc=to_ts(b.get("createdAt")), role=role, kind=kind,
                        model=(b.get("modelInfo") or {}).get("modelName") if role == "user" else last_model,
                        text=text, content_json=cj, attachments=att, source_flags=js(flags),
                        lake_path=glob_rel, locator=f"cursorDiskKV:bubbleId:{cid}:{bid}" + (f"#{bi}" if bi else ""))
                    stats[f"bubbleEvent:{role}:{kind}"] += 1

            seen = set()
            for hi, h in enumerate(d.get("fullConversationHeadersOnly") or []):
                bid = h.get("bubbleId")
                seen.add(bid)
                if bid in bs:
                    emit_bubble(bid, bs[bid], {"store": "bubble"}, True)
                else:                                   # header points at a bubble the database no longer holds
                    seq += 1
                    stats["headerWithoutBubble"] += 1
                    add(event_id=eid(PRODUCT, cid, "hdr", hi), seq=seq, native_id=bid, role="meta", kind="meta",
                        content_json=js(h), source_flags=js({"store": "header", "bubbleMissing": True,
                                                             "bubbleType": h.get("type")}),
                        lake_path=glob_rel, locator=f"cursorDiskKV:composerData:{cid}.fullConversationHeadersOnly[{hi}]")
            orphans = sorted((bid for bid in bs if bid not in seen), key=lambda x: ((bs[x] or {}).get("createdAt") or "", x))
            for bid in orphans:
                stats["bubbleNotInHeaders"] += 1
                emit_bubble(bid, bs[bid], {"store": "bubble", "notInHeaders": True}, None)

            # model-context messages (what the model saw last)
            for pi, h in enumerate(hashes):
                msg, how = load_blob(con, h)
                stats[f"kvBlob:{how}"] += 1
                loc = f"cursorDiskKV:agentKv:blob:{h}"
                flags0 = {"store": "agentKv", "position": pi}
                if first_owner.get(h) != f"{inst['name']}:{cid}":
                    flags0["replayed"] = True
                if how != "json" or not isinstance(msg, dict) or "role" not in msg:
                    seq += 1
                    if how != "missing" and isinstance(msg, dict):
                        unknown_bubble["agentKv:nonMessageJson"] += 1
                    add(event_id=eid(PRODUCT, cid, "kv", pi), seq=seq, native_id=h, role="meta", kind="meta",
                        content_json=js(msg) if isinstance(msg, dict) else js({"bytes": len(msg) if msg else 0}),
                        source_flags=js(dict(flags0, blob=how)), lake_path=glob_rel, locator=loc)
                    continue
                if msg.get("role") == "user":
                    raw_user["agentKv"] += 1
                if msg.get("role") not in ("system", "user", "assistant", "tool"):
                    unknown_bubble[f"agentKv:role={msg.get('role')}"] += 1
                if (msg.get("role") == "user" and isinstance(msg.get("content"), str)
                        and not cwd and "Workspace Path:" in msg["content"]):
                    m = re.search(r"Workspace Path: (.+)", msg["content"])
                    cwd = m.group(1).strip() if m else cwd
                for bi, (role, kind, text, cj, att, model, blk) in enumerate(kv_events(msg)):
                    seq += 1
                    add(event_id=eid(PRODUCT, cid, "kv", pi, bi), seq=seq, native_id=h, role=role, kind=kind,
                        model=model, text=text, content_json=cj, attachments=att,
                        source_flags=js(flags0), lake_path=glob_rel, locator=f"{loc}#{blk}")
                    stats[f"kvEvent:{role}:{kind}"] += 1

            for ckid, v in sorted((k.split(":", 2)[2], v) for k, v in con.execute(
                    "select key, value from cursorDiskKV where key >= ? and key < ?",
                    (f"checkpointId:{cid}:", f"checkpointId:{cid};"))):
                seq += 1
                stats["checkpoint"] += 1
                add(event_id=eid(PRODUCT, cid, "ck", ckid), seq=seq, native_id=ckid, role="meta", kind="meta",
                    content_json=v if isinstance(v, str) else (v.decode() if v else None),
                    source_flags=js({"store": "checkpoint"}), lake_path=glob_rel,
                    locator=f"cursorDiskKV:checkpointId:{cid}:{ckid}")

            for r in rows:
                w.add(**base, cwd=cwd, **r)
            all_sessions.append(cid)

            # copies report: database chat vs workspace header listing vs agent transcript
            n_db = len(bs)
            cand = [{"path": glob_rel + f"#composerData:{cid}", "records": n_db, "recordUnit": "bubbles"}]
            for wp in inst["ws_listing"].get(cid) or []:
                cand.append({"path": wp + "#composer.composerData", "records": 0, "recordUnit": "header only"})
            if cid in transcripts:
                tp = transcripts[cid]
                tu = [norm_query(t) for t in transcript_user_texts(tp)]
                n_t = sum(1 for _ in open(tp, encoding="utf-8"))
                db_user = [norm_query((bs[h["bubbleId"]] or {}).get("text") or "")
                           for h in d.get("fullConversationHeadersOnly") or []
                           if h.get("type") == 1 and h.get("bubbleId") in bs]
                all_user = [norm_query((b or {}).get("text") or "") for b in bs.values() if (b or {}).get("type") == 1]
                is_prefix = len(tu) <= len(db_user) and all(same_message(a, b) for a, b in zip(tu, db_user))
                missing = sum(1 for a in tu if not any(same_message(a, b) for b in all_user))
                cand.append({"path": lake_rel(tp), "records": n_t, "recordUnit": "jsonl lines",
                             "userMessages": len(tu), "userTextsArePrefixOfChosenHeaderOrder": is_prefix,
                             "userTextsMissingFromChosen": missing})
                if n_t > n_db:
                    stats["transcriptLongerThanDb"] += 1
                if not is_prefix:
                    stats["transcriptNotPrefixOfHeaderOrder"] += 1
                stats["transcriptUserTextsMissingFromDb"] += missing
            copies[cid] = {"install": inst["name"], "candidates": cand, "chosen": cand[0]["path"]}
        unmatched = set(transcripts) - set(comps)
        if unmatched:
            sys.exit(f"agent transcripts without a database chat (no reader path for them): {sorted(unmatched)}")

        # prompt-box history per workspace database
        for wp in inst["workspaces"]:
            wcon = connect(wp)
            wsname = os.path.basename(os.path.dirname(wp)) if wp.endswith("state.vscdb") else os.path.basename(wp)[:-6]
            sid = f"aiService:{inst['name']}:{wsname}"
            rel = lake_rel(wp)
            items = []
            for key in ("aiService.prompts", "aiService.generations"):
                r = wcon.execute("select value from ItemTable where key=?", (key,)).fetchone()
                for i, x in enumerate(json.loads(r[0]) if r else []):
                    items.append((key, i, x))
            ws_comp = wcon.execute("select value from ItemTable where key='composer.composerData'").fetchone()
            wcon.close()
            if not items:
                continue
            base = dict(client="ide", host=host, session_id=sid, session_title=None, is_subagent=False, lake_path=rel)
            ws_meta = {"install": inst["name"], "workspaceDatabase": rel,
                       "composerIds": [h["composerId"] for h in (json.loads(ws_comp[0]).get("allComposers") or [])]
                       if ws_comp else None}
            w.add(event_id=eid(PRODUCT, sid, "meta"), seq=0, role="meta", kind="meta", content_json=js(ws_meta),
                  source_flags=js({"store": "aiService"}), locator="ItemTable", **base)
            for seq, (key, i, x) in enumerate(items, 1):
                flags = {"store": key, **{k: v for k, v in x.items() if k not in ("text", "textDescription", "unixMs")}}
                w.add(event_id=eid(PRODUCT, sid, key, i), seq=seq, native_id=x.get("generationUUID"),
                      ts_utc=to_ts(x.get("unixMs")), role="meta", kind="meta",
                      text=x.get("text") if "text" in x else x.get("textDescription"),
                      source_flags=js(flags), locator=f"ItemTable:{key}[{i}]", **base)
                stats[f"aiService:{key}"] += 1
            all_sessions.append(sid)
        con.close()

    total = w.close()
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "cursorCopies.json"), "w") as f:
        json.dump(copies, f, indent=1)
    summary = {"sessions": len(all_sessions), "events": total, "stats": dict(stats),
               "rawUserRecords": dict(raw_user), "unknownTypes": dict(unknown_bubble),
               "notEmitted": dict(not_emitted)}
    with open(os.path.join(REPORTS, "cursorReaderStats.json"), "w") as f:
        json.dump(summary, f, indent=1)
    print(json.dumps(summary, indent=1))
    return total


if __name__ == "__main__":
    main()
