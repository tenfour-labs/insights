"""ChatGPT account exports (chatgpt.com web, desktop, mobile, voice) -> events.

Raw shape: conversations-NNN.json, each a list of conversations. A conversation
stores its messages as a tree in `mapping` (node id -> {parent, children, message}).
Editing an earlier prompt or regenerating an answer adds a sibling branch. The
field `current_node` names the leaf the user last saw; walking parents from that
leaf gives the main path. Every node is kept; `on_main_path` marks the branch.

Two exports are in the lake, and they hold complementary record types:
  2026-04-17  an unpacked folder. Keeps tool calls, tool results, hidden system records, and
              custom-instruction records.
  2026-11-11  a zip, read in place. Covers 672 later conversations. Its format leaves out tool
              calls, tool results, and hidden records, including for the older conversations.
So this reader merges them per conversation: every node of the older export is kept, and a node
that only the newer export holds is added under the parent the newer export gives it. Each event
points at the file it came from.
"""
import glob, hashlib, io, json, os, re, sys, zipfile

from common import RAW, ROOT, EventWriter, eid, js, lake_rel, snapshot_of, to_ts

FOLDER_GLOB = os.path.join(RAW, "gathered/claudeHistoryReview/exports/chatgpt*/conversations-[0-9]*.json")
ZIP_GLOB = os.path.join(ROOT, "lake/raw/*/exportArchives/openaiAccountExports/*.zip")
ZIP_DEEP_GLOB = os.path.join(ROOT, "lake/raw/*/exportArchives/openaiAccountExports/**/*.zip")
USER_FLAGS = ("voice_mode_message", "bidi_voice_mode_message", "dictation", "message_source", "is_visually_hidden_from_conversation",
              "is_user_system_message", "targeted_reply", "paragen_variant_choice", "system_hints",
              "triggered_by_system_hint_suggestion", "voice_session_id", "real_time_audio_has_video",
              "async_source", "thinking_effort", "deep_research_version", "open_in_canvas_view", "message_type")
CONV_FIELDS = ("create_time", "update_time", "default_model_slug", "gizmo_id", "gizmo_type", "is_archived",
               "is_starred", "voice", "conversation_origin", "conversation_template_id", "is_do_not_remember",
               "memory_scope", "async_status", "atlas_mode_enabled")


def content_text(content):
    """Return (text, attachments) for one message's content object."""
    cty = content.get("content_type")
    att = []
    if cty in ("text", "multimodal_text"):
        out = []
        for p in content.get("parts") or []:
            if isinstance(p, str):
                out.append(p)
            elif isinstance(p, dict):
                pt = p.get("content_type")
                if pt == "audio_transcription":
                    out.append(p.get("text") or "")
                elif pt == "image_asset_pointer":
                    att.append({"type": "image", "pointer": p.get("asset_pointer"), "bytes": p.get("size_bytes"),
                                "width": p.get("width"), "height": p.get("height")})
                elif pt in ("real_time_user_audio_video_asset_pointer", "audio_asset_pointer"):
                    a = p.get("audio_asset_pointer") or p
                    att.append({"type": "audio", "pointer": a.get("asset_pointer"), "format": a.get("format"),
                                "startSeconds": p.get("audio_start_timestamp"),
                                "hasVideo": bool(p.get("video_container_asset_pointer"))})
                else:
                    att.append({"type": pt, "raw": p})
        return "\n".join(out), att
    if cty == "user_editable_context":
        return "\n\n".join(x for x in (content.get("user_profile"), content.get("user_instructions")) if x), att
    if cty == "thoughts":
        return "\n\n".join(f"{t.get('summary') or ''}\n{t.get('content') or ''}".strip()
                           for t in content.get("thoughts") or []), att
    if cty == "reasoning_recap":
        return content.get("content") or "", att
    if cty in ("code", "execution_output", "system_error"):
        return content.get("text") or "", att
    if cty in ("tether_quote", "sonic_webpage"):
        head = " ".join(x for x in (content.get("title"), content.get("url")) if x)
        return (head + "\n" if head else "") + (content.get("text") or ""), att
    if cty == "tether_browsing_display":
        return content.get("result") or content.get("summary") or "", att
    return json.dumps(content, ensure_ascii=False), att


def kind_of(role, cty, recipient):
    if role == "user":
        return "context_injection" if cty == "user_editable_context" else "message"
    if role == "assistant":
        if cty in ("thoughts", "reasoning_recap"):
            return "thinking"
        return "message" if recipient in (None, "all") else "tool_call"
    if role == "tool":
        return "tool_result"
    return "system_prompt" if role == "system" else "meta"


def _extract_zip_date(zpath, raw_root=None):
    base = os.path.basename(zpath)
    m = re.search(r"(20\d{2})-(\d{2})-(\d{2})", base)
    if m:
        return "".join(m.groups())
    snap = snapshot_of(zpath, raw_root=raw_root)
    ms = re.match(r"^(20\d{2})(\d{2})(\d{2})", snap or "")
    if ms:
        return "".join(ms.groups())
    return "00000000"


def _zip_account_hint(zpath):
    base = os.path.basename(zpath)
    if "__" in base:
        parts = base.split("__")
        if "openai" in parts:
            idx = parts.index("openai")
            if idx + 1 < len(parts) - 1:
                return parts[idx + 1]
    parent = os.path.basename(os.path.dirname(zpath))
    if parent and parent != "openaiAccountExports":
        return parent
    return None


def _is_conversation_member(name):
    base = os.path.basename(name)
    return base == "conversations.json" or (base.startswith("conversations-") and base.endswith(".json"))


class Export:
    """One export: where it is, and how to read a member file from it."""

    def __init__(self, label, files, read, rel, sort_key, account_hint=None):
        self.label, self.files, self.read, self.rel, self.sort_key = label, files, read, rel, sort_key
        self.account_hint = account_hint

    def load(self, name):
        try:
            return json.loads(self.read(name))
        except (KeyError, FileNotFoundError):
            return None


def find_exports(root=None):
    """Every ChatGPT export in the lake, oldest first."""
    base_root = root or ROOT
    folder_glob = os.path.join(base_root, "lake/raw", os.environ.get("AICORPUS_SNAPSHOT", "20261110"),
                               "gathered/claudeHistoryReview/exports/chatgpt*/conversations-[0-9]*.json") if root else FOLDER_GLOB
    zip_globs = [
        os.path.join(base_root, "lake/raw/*/exportArchives/openaiAccountExports/*.zip"),
        os.path.join(base_root, "lake/raw/*/exportArchives/openaiAccountExports/**/*.zip"),
    ] if root else [ZIP_GLOB, ZIP_DEEP_GLOB]

    out = []
    by_dir = {}
    for path in sorted(glob.glob(folder_glob)):
        by_dir.setdefault(os.path.dirname(path), []).append(os.path.basename(path))
    for d, names in by_dir.items():
        out.append(Export(os.path.basename(d), names,
                          read=lambda n, d=d: open(os.path.join(d, n), "rb").read(),
                          rel=lambda n, d=d: lake_rel(os.path.join(d, n), root=base_root),
                          sort_key=os.path.basename(d)[-8:]))            # chatgpt20260417 -> 20260417

    zip_paths = sorted(set(p for g in zip_globs for p in glob.glob(g, recursive=True)))
    seen_labels = set()
    for zpath in zip_paths:
        try:
            zf = zipfile.ZipFile(zpath)
        except zipfile.BadZipFile:
            continue
        names = sorted(n for n in zf.namelist() if _is_conversation_member(n) and not n.startswith("__MACOSX/"))
        if not names:
            zf.close()
            continue
        raw_root = os.path.join(base_root, "lake/raw")
        date = _extract_zip_date(zpath, raw_root=raw_root)
        snap = snapshot_of(zpath, raw_root=raw_root) or "zip"
        orig = os.path.basename(zpath).split("__")[-1]
        hint = _zip_account_hint(zpath)
        short_id = hashlib.sha1(lake_rel(zpath, root=base_root).encode()).hexdigest()[:8]
        parts = [snap]
        if hint:
            parts.append(hint)
        parts.append(f"{orig[:16]}-{date}-{short_id}")
        label = ":".join(parts)
        while label in seen_labels:
            label += "_"
        seen_labels.add(label)
        out.append(Export(label, names,
                          read=lambda n, zf=zf: zf.read(n),
                          rel=lambda n, zpath=zpath: lake_rel(zpath, root=base_root) + "::" + n,
                          sort_key=(date, snap, label), account_hint=hint))
    return sorted(out, key=lambda e: e.sort_key if isinstance(e.sort_key, tuple) else (e.sort_key, "", e.label))


def main():
    exports = find_exports()
    if not exports:
        sys.exit("no ChatGPT export found in the lake")
    default_account = None
    export_accounts = {}
    for ex in exports:
        acct = (ex.load("user.json") or {}).get("email") or ex.account_hint
        export_accounts[ex.label] = acct
        default_account = default_account or acct

    # ---- merge the exports, one (account, conversation_id) at a time ----
    convs, order = {}, []
    stats = {"exports": [e.label for e in exports], "accounts": sorted({a for a in export_accounts.values() if a}),
             "conversations": 0, "onlyInOneExport": {},
             "nodesAddedByNewerExport": 0, "conversationsContinuedInNewerExport": 0}
    for ex in exports:
        only_here = 0
        ex_account = export_accounts.get(ex.label) or default_account
        for fname in ex.files:
            rel = ex.rel(fname)
            for ci, conv in enumerate(json.loads(ex.read(fname))):
                cid = conv.get("conversation_id") or conv.get("id")
                ckey = (ex_account or "", cid)
                mapping = conv.get("mapping") or {}
                if ckey not in convs:
                    only_here += 1
                    order.append(ckey)
                    convs[ckey] = {"cid": cid, "account": ex_account, "conv": conv, "rel": rel, "ci": ci,
                                   "exports": [ex.label],
                                   "mapping": {nid: dict(node, children=list(node.get("children") or []))
                                               for nid, node in mapping.items()},
                                   "origin": {nid: (rel, ci) for nid in mapping}}
                    continue
                m = convs[ckey]
                m["exports"].append(ex.label)
                added = [nid for nid in mapping if nid not in m["mapping"]]
                for nid in added:
                    node = mapping[nid]
                    m["mapping"][nid] = dict(node, children=list(node.get("children") or []))
                    m["origin"][nid] = (rel, ci)
                for nid in added:                       # hang each added node under its parent
                    par = mapping[nid].get("parent")
                    if par in m["mapping"] and nid not in m["mapping"][par]["children"]:
                        m["mapping"][par]["children"].append(nid)
                if added:                               # the conversation went on after the older export
                    stats["nodesAddedByNewerExport"] += len(added)
                    stats["conversationsContinuedInNewerExport"] += 1
                    m["conv"], m["rel"], m["ci"] = conv, rel, ci
        stats["onlyInOneExport"][ex.label] = only_here
    for label in stats["onlyInOneExport"]:
        stats["onlyInOneExport"][label] = sum(1 for m in convs.values() if m["exports"] == [label])

    w = EventWriter("chatgpt")
    for ckey in order:
        m = convs[ckey]
        cid, account, conv, mapping = m["cid"], m["account"], m["conv"], m["mapping"]
        stats["conversations"] += 1
        # The newer export format stores each node's parent and may leave `children` empty. Add any
        # node missing from its parent's list, oldest first, so the walk below reaches it.
        listed = {c for node in mapping.values() for c in node["children"]}
        unlisted = [nid for nid, node in mapping.items() if nid not in listed and node.get("parent") in mapping]
        unlisted.sort(key=lambda nid: ((mapping[nid].get("message") or {}).get("create_time") or 0))
        for nid in unlisted:
            mapping[mapping[nid]["parent"]]["children"].append(nid)
        stats["childLinksRebuilt"] = stats.get("childLinksRebuilt", 0) + len(unlisted)
        main_path, n = set(), conv.get("current_node")
        while n and n not in main_path:
            main_path.add(n); n = (mapping.get(n) or {}).get("parent")
        base = dict(client=("mobile" if conv.get("conversation_origin") == "apple" else None), account=account,
                    host="export", session_id=cid, session_title=conv.get("title"), is_subagent=False)
        meta = {k: conv.get(k) for k in CONV_FIELDS if conv.get(k) is not None}
        if len(m["exports"]) > 1:
            meta["inExports"] = m["exports"]
        w.add(event_id=eid("chatgpt", cid, "meta"), seq=0, role="meta", kind="meta",
              ts_utc=to_ts(conv.get("create_time")), model=conv.get("default_model_slug"),
              content_json=js(meta), lake_path=m["rel"], locator=f"[{m['ci']}]", on_main_path=True, **base)
        roots = [k for k, v in mapping.items() if not v.get("parent") or v.get("parent") not in mapping]
        stack, seq, seen = list(reversed(roots)), 0, set()
        while stack:                                   # depth-first, children in stored order
            nid = stack.pop()
            if nid in seen:
                continue
            seen.add(nid)
            node = mapping[nid]
            stack.extend(reversed([c for c in node.get("children") or [] if c in mapping]))
            msg = node.get("message")
            if not msg:
                continue
            seq += 1
            role = (msg.get("author") or {}).get("role")
            content = msg.get("content") or {}
            cty = content.get("content_type")
            md = msg.get("metadata") or {}
            text, att = content_text(content)
            for a in md.get("attachments") or []:
                att.append({"type": "file", "id": a.get("id"), "name": a.get("name"),
                            "mime": a.get("mime_type") or a.get("mimeType"), "bytes": a.get("size")})
            flags = {"content_type": cty}
            if (msg.get("author") or {}).get("name"):
                flags["author_name"] = msg["author"]["name"]
            if msg.get("recipient") not in (None, "all"):
                flags["recipient"] = msg["recipient"]
            if msg.get("status") and msg["status"] != "finished_successfully":
                flags["status"] = msg["status"]
            if msg.get("weight") == 0:
                flags["weight"] = 0
            for k in USER_FLAGS:
                if md.get(k) not in (None, False, "", [], {}):
                    flags[k] = md[k]
            if (md.get("finish_details") or {}).get("type") not in (None, "stop"):
                flags["finish"] = md["finish_details"]["type"]
            rel, ci = m["origin"][nid]
            keep_cj = cty != "text" or bool(set(content) - {"content_type", "parts"})
            w.add(event_id=eid("chatgpt", cid, nid), seq=seq, native_id=nid, parent_native_id=node.get("parent"),
                  on_main_path=nid in main_path, ts_utc=to_ts(msg.get("create_time")), role=role,
                  kind=kind_of(role, cty, msg.get("recipient")), model=md.get("model_slug"),
                  text=text if text != "" else None,
                  content_json=js(content) if keep_cj else None,
                  attachments=js(att), source_flags=js(flags), lake_path=rel, locator=f"[{ci}].mapping.{nid}", **base)

    # Thumbs up / thumbs down the user gave on answers. The same rating can sit in multiple exports.
    n_fb, seen_fb = 0, set()
    for ex in exports:
        ex_account = export_accounts.get(ex.label) or default_account
        for i, fb in enumerate(ex.load("message_feedback.json") or []):
            fb_key = (ex_account or "", fb.get("id"))
            if fb_key in seen_fb:
                continue
            seen_fb.add(fb_key)
            w.add(event_id=eid("chatgpt", fb.get("conversation_id"), "feedback", fb.get("id")), account=ex_account,
                  host="export", session_id=fb.get("conversation_id"), is_subagent=False, seq=1_000_000 + n_fb,
                  native_id=fb.get("id"), on_main_path=True, ts_utc=to_ts(fb.get("create_time")), role="user",
                  kind="feedback", text=fb.get("rating"), content_json=js(fb),
                  lake_path=ex.rel("message_feedback.json"), locator=f"[{i}]")
            n_fb += 1

    # Group chats. Deduplicate across multiple exports of the same account (newest export wins for
    # chat metadata while preserving every distinct message id across exports).
    n_gc = 0
    merged_gc = {}
    gc_order = []
    for ex in exports:
        ex_account = export_accounts.get(ex.label) or default_account
        for gi, chat in enumerate((ex.load("group_chats.json") or {}).get("chats") or []):
            gkey = (ex_account or "", str(chat.get("id")))
            if gkey not in merged_gc:
                gc_order.append(gkey)
                merged_gc[gkey] = {"account": ex_account, "chat": chat, "rel": ex.rel("group_chats.json"),
                                   "gi": gi, "messages": {}, "msg_order": []}
            else:
                merged_gc[gkey]["chat"] = chat
                merged_gc[gkey]["rel"] = ex.rel("group_chats.json")
                merged_gc[gkey]["gi"] = gi
            rec = merged_gc[gkey]
            for mi, msg in enumerate(chat.get("messages") or []):
                mid = msg.get("id") or f"idx:{mi}"
                if mid not in rec["messages"]:
                    rec["msg_order"].append(mid)
                rec["messages"][mid] = (msg, ex.rel("group_chats.json"), gi, mi)
    for gkey in gc_order:
        rec = merged_gc[gkey]
        chat = rec["chat"]
        sid = "groupchat-" + str(chat.get("id"))
        members = chat.get("members") or []
        flags = {"store": "group_chats.json", "groupChat": True, "memberCount": len(members)}
        common = dict(account=rec["account"], host="export", session_id=sid, session_title=chat.get("name"),
                      is_subagent=False, on_main_path=True)
        w.add(event_id=eid("chatgpt", sid, "meta"), seq=0, role="meta", kind="meta",
              ts_utc=to_ts(chat.get("created_at")),
              content_json=js({k: v for k, v in chat.items() if k != "messages"}),
              source_flags=js(flags), lake_path=rec["rel"], locator=f"chats[{rec['gi']}]", **common)
        for seq_idx, mid in enumerate(rec["msg_order"], 1):
            msg, mrel, mgi, mmi = rec["messages"][mid]
            att = [{"type": "file", "raw": a} for a in msg.get("attachments") or []]
            w.add(event_id=eid("chatgpt", sid, msg.get("id") or mid), seq=seq_idx, native_id=msg.get("id"),
                  ts_utc=to_ts(msg.get("created_at")), role=msg.get("role"), kind="message",
                  text=msg.get("text") or None, attachments=js(att), source_flags=js(flags),
                  lake_path=mrel, locator=f"chats[{mgi}].messages[{mmi}]", **common)
            n_gc += 1
    total = w.close()
    stats.update(feedbackRows=n_fb, groupChatMessages=n_gc, events=total)
    with open(os.path.join(ROOT, "warehouse/reports/chatgptExportChecks.json"), "w") as fh:
        json.dump(stats, fh, indent=1)
    print(json.dumps(stats, indent=1))
    return total


if __name__ == "__main__":
    main()
